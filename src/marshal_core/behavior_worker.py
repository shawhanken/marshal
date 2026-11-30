"""Standalone stdlib-only worker. Its cwd holds the selected revision's Python sources."""
import ast
from copy import deepcopy
from contextlib import redirect_stdout
import importlib
import importlib.util
import json
import pathlib
from pathlib import Path
import sys
import tomllib


def _same(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(v, b[k]) for k, v in a.items())
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return a == b


def _case(writer, factory, reader, case, spans, paths):
    hits = {}

    def trace(frame, event, arg):
        file = paths.get(frame.f_code.co_filename)
        if file is None:
            return None
        if event == "line" and any(lo <= frame.f_lineno <= hi for lo, hi in spans[file]):
            label = (file, frame.f_code.co_qualname)
            if label not in hits:
                chain = []
                call = frame
                while call:
                    fn = call.f_code
                    if fn.co_filename.startswith(str(Path.cwd()) + "/"):
                        chain.append(fn.co_qualname)
                    call = call.f_back
                hits[label] = {"file": file, "line": frame.f_lineno, "definition_line": frame.f_code.co_firstlineno,
                               "calls": list(reversed(chain))}
        return trace

    expected = case.get("expected", case["input"])
    values = deepcopy(case["input"])
    row = {}
    try:
        sys.settrace(trace)
        try:
            if factory:
                obj = factory()
                for key, value in values.items():
                    obj[key] = value
                values = obj
            encoded = writer(values)
        finally:
            sys.settrace(None)
        restored = reader(encoded)
        row["outcome"] = "pass" if _same(restored, expected) else "fail"
        if row["outcome"] == "fail":
            row["observed"] = repr(restored)[:300]
    except (ImportError, OSError) as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"[:300]
    except Exception as exc:
        row.update(outcome="fail", exception=f"{type(exc).__name__}: {exc}"[:300])
    row["changed_functions"] = list(hits.values())
    return row


def _set_slot(data, path, value):
    if not path:
        return value
    parent = data
    for part in path[:-1]:
        parent = parent[part]
    parent[path[-1]] = value
    return data


def _slot_type(slot, helpers):
    if not slot:
        return None
    if slot["type"] != "str_subclass":
        return getattr(pathlib, slot["type"])
    name, file = slot["module"], slot["file"]
    if helpers.get(file) != slot["blob"]:
        raise ValueError("recorded text type source missing or changed")
    path = Path.cwd() / file
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[name]
            raise
    if Path(getattr(module, "__file__", "") or "").resolve() != path:
        raise ValueError("text type resolved outside its pinned file")
    cls = module
    for attr in slot["qualname"].split("."):
        cls = getattr(cls, attr)
    if not isinstance(cls, type) or not issubclass(cls, str) or cls.__module__ != name:
        raise ValueError("recorded type is not a local str subclass")
    return cls


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for child in (value.values() if isinstance(value, dict) else value):
            yield from _strings(child)


def _bound_cases(recipe, mod, writer, reader, suite, spans, paths, helpers=None, skip_defaults=False):
    """Validate the unchanged example before substituting any historical inputs."""
    options = recipe["options"]
    constructors = {}
    for k, option in options.items():
        if "class" in option:
            cls = getattr(mod, option["class"], None)
            if not isinstance(cls, type) or cls.__module__.split(".")[0] != mod.__name__:
                return {"error": f"public constructor {option['class']} unavailable"}
            constructors[k] = cls
    slot = recipe["slot"]
    try:
        constructor = _slot_type(slot, helpers or {})
    except Exception as exc:
        return {"error": f"input type unavailable: {type(exc).__name__}: {exc}"[:300]}
    literals = {k: tuple(opt["tuple"]) if "tuple" in opt else opt["literal"]
                for k, opt in options.items() if k not in constructors}

    def encode(data):
        if slot:
            v = data
            for part in slot["path"]:
                v = v[part]
            data = _set_slot(data, slot["path"], constructor(v))
        kwargs = {**literals, **{k: cls() for k, cls in constructors.items()}}
        return writer(data, **kwargs)

    def exercise(data):
        expected = deepcopy(data)
        if slot and slot["type"] != "str_subclass":
            v = data
            for part in slot["path"]:
                v = v[part]
            expected = _set_slot(expected, slot["path"], str(constructor(v)))
        return _case(encode, None, reader, {"input": data, "expected": expected}, spans, paths)

    control = exercise(recipe["fixture"])
    rows = []
    if control.get("outcome") == "pass" and not (skip_defaults and not options and not slot):
        seen = set()
        for case in suite["cases"]:
            if not slot:
                rows.append({"id": case["id"], **exercise(case["input"])})
                continue
            for value in _strings(case["input"]):
                if value in seen:
                    continue
                seen.add(value)
                if len(rows) == 64:
                    return {"control": control, "variants": rows, "truncated": True}
                data = deepcopy(recipe["fixture"])
                data = _set_slot(data, slot["path"], value)
                rows.append({"id": case["id"], "value": value, **exercise(data)})
    return {"control": control, "variants": rows, "truncated": False}


def _coverage(ranges, cases):
    reached = {(hit["file"], hit["definition_line"]) for row in cases.values() for hit in row["changed_functions"]}
    unseen, unparsed = [], []
    for name, spans in ranges.items():
        path = Path(name)
        if not spans or not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_bytes(), name)
        except (SyntaxError, ValueError):
            unparsed.append(name)
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            start = min([node.lineno] + [decorator.lineno for decorator in node.decorator_list])
            if (name, start) not in reached and any(lo <= node.end_lineno and hi >= start for lo, hi in spans):
                unseen.append({"file": name, "line": start, "name": node.name})
    return ({"reached_changed_line": bool(reached), "unobserved_count": len(unseen),
             "unobserved_functions": unseen[:20], "unparsed_files": unparsed}, unseen)


def run(req):
    base = Path.cwd()
    local = base / req["package"]
    sys.path.insert(0, str(local.parent))
    mod = importlib.import_module(req["module"])
    # An already-loaded stdlib module can have the same name as the target.
    if Path(getattr(mod, "__file__", "") or "") not in (local, local / "__init__.py"):
        raise ValueError("entry point did not resolve to the selected Git sources")
    factory = None
    if req.get("adapter") is not None:
        ns = {"__name__": "marshal_local_adapter"}
        exec(compile(req["adapter"], "<marshal_local_adapter>", "exec"), ns)
        writer = ns["bind"](mod)
    else:
        writer = getattr(mod, req["writer"])
        factory = getattr(mod, req["factory"]) if req["factory"] else None
    if not callable(writer) or (factory is not None and not callable(factory)):
        raise ValueError("entry point is not callable")
    reader = {"toml": tomllib.loads, "json": json.loads}[req["suite"]["reader"]]
    paths = {str(base / p): p for p in req["ranges"]}
    if "bindings" in req:
        return {"bindings": [_bound_cases(r, mod, writer, reader, req["suite"], req["ranges"], paths,
                                          req.get("helpers"), req.get("skip_defaults", False))
                             for r in req["bindings"]]}
    cases = {c["id"]: _case(writer, factory, reader, c, req["ranges"], paths)
             for c in req["suite"]["cases"]}
    coverage, unseen = _coverage(req["ranges"], cases)
    out = {"cases": cases, "coverage": coverage}
    if req.get("find_gaps"):
        out["binding_targets"] = unseen
    return out


if __name__ == "__main__":
    request = json.load(sys.stdin)
    try:
        with redirect_stdout(sys.stderr):
            result = run(request)
    except SyntaxError as exc:
        result = {"error": f"SyntaxError: {exc}"[:300]}
        source = Path(exc.filename or "")
        if source.is_absolute() and source.is_relative_to(Path.cwd()):
            result.update(kind="source_syntax_error", file=source.relative_to(Path.cwd()).as_posix(),
                          line=exc.lineno, python=sys.version.split()[0])
    except Exception as exc:
        result = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    print(json.dumps(result))

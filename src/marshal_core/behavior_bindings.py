"""Read a small, declarative subset of positive Python writer tests from a Git snapshot."""
import ast
from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import sys

from marshal_core.impact import _files, _hunks, git


@dataclass(frozen=True)
class Ref:
    name: str


@dataclass(frozen=True)
class Instance:
    name: str
    args: tuple


@dataclass(frozen=True)
class WriterCall:
    line: int
    data: object
    options: dict


_UNKNOWN = object()
_PATHS = {"pathlib." + name for name in ("Path", "PurePath", "PurePosixPath", "PureWindowsPath")}


def _value(node, env, entry):
    if isinstance(node, ast.Name):
        return env.get(node.id, _UNKNOWN)
    if isinstance(node, ast.Constant) and type(node.value) in (str, int, float, bool, type(None)):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        v = _value(node.operand, env, entry)
        return -v if type(v) in (int, float) else _UNKNOWN
    if isinstance(node, ast.Attribute):
        base = _value(node.value, env, entry)
        return Ref(base.name + "." + node.attr) if isinstance(base, Ref) else _UNKNOWN
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_value(child, env, entry) for child in node.elts]
    if isinstance(node, ast.Dict):
        keys = [_value(k, env, entry) for k in node.keys]
        if all(isinstance(k, str) for k in keys):
            return dict(zip(keys, (_value(v, env, entry) for v in node.values)))
    if isinstance(node, ast.Call):
        ref = _value(node.func, env, entry)
        if isinstance(ref, Ref):
            args = tuple(_value(a, env, entry) for a in node.args)
            if ref.name == entry and len(args) == 1:
                if all(k.arg and not k.arg.startswith("_") for k in node.keywords):
                    return WriterCall(node.lineno, args[0], {k.arg: _value(k.value, env, entry) for k in node.keywords})
            if not node.keywords:
                if ref.name in {"json.loads", "tomllib.loads", entry.rsplit(".", 1)[0] + ".loads"} and len(args) == 1:
                    return args[0] if isinstance(args[0], WriterCall) else _UNKNOWN
                return Instance(ref.name, args)
    return _UNKNOWN


def _recipe(call, module):
    options = {}
    for key, v in call.options.items():
        if isinstance(v, Instance) and not v.args and v.name.rpartition(".")[0] == module:
            name = v.name.rpartition(".")[2]
            if name.startswith("_"):
                return None
            options[key] = {"class": name}
        elif type(v) in (str, int, float, bool, type(None)):
            options[key] = {"literal": v}
        else:
            return None
    slots = []
    remaining = 256

    def plain(value, path):
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            raise ValueError("test fixture exceeds binding budget")
        if isinstance(value, Instance) and value.name in _PATHS and len(value.args) == 1 and isinstance(value.args[0], str):
            slots.append({"path": path, "type": value.name.split(".")[1]})
            return value.args[0]
        if isinstance(value, dict):
            return {k: plain(v, [*path, k]) for k, v in value.items()}
        if isinstance(value, list):
            return [plain(v, [*path, i]) for i, v in enumerate(value)]
        if type(value) in (str, int, float, bool, type(None)):
            return value
        raise ValueError("unsupported test input")

    try:
        fixture = plain(call.data, [])
    except ValueError:
        return None
    if len(slots) > 1 or (slots and not slots[0]["path"]) or not (slots or options):
        return None
    return {"options": options, "fixture": fixture, "slot": slots[0] if slots else None}


def _import(stmt, env):
    for alias in stmt.names:
        if isinstance(stmt, ast.Import):
            name = alias.asname or alias.name.split(".")[0]
            env[name] = Ref(alias.name if alias.asname else name)
        elif not stmt.level and alias.name != "*":
            env[alias.asname or alias.name] = Ref(f"{stmt.module}.{alias.name}")
        else:
            env.clear()


def _version_guard(test, env, entry):
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1):
        return None
    left, right = (_value(n, env, entry) for n in (test.left, test.comparators[0]))
    if left == Ref("sys.version_info"):
        left, right = right, left
        op = {ast.GtE: ast.LtE, ast.Gt: ast.Lt}.get(type(test.ops[0]))
    else:
        op = type(test.ops[0])
    if right == Ref("sys.version_info") and isinstance(left, list) and all(type(i) is int for i in left):
        if op is ast.LtE:
            return tuple(left) <= sys.version_info
        if op is ast.Lt:
            return tuple(left) < sys.version_info
    return None


def _asserted_calls(body, env, entry):
    for stmt in body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _import(stmt, env)
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            env[stmt.targets[0].id] = _value(stmt.value, env, entry)
        elif isinstance(stmt, ast.If):
            active = _version_guard(stmt.test, env, entry)
            if active is None:
                return
            yield from _asserted_calls(stmt.body if active else stmt.orelse, env.copy(), entry)
            return  # Bindings after a branch need control-flow analysis.
        elif isinstance(stmt, ast.Assert) and isinstance(stmt.test, ast.Compare):
            eq = stmt.test
            if len(eq.ops) == 1 and isinstance(eq.ops[0], ast.Eq):
                for expr in (eq.left, eq.comparators[0]):
                    value = _value(expr, env, entry)
                    if isinstance(value, WriterCall):
                        yield value
        elif (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
              and isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr == "assertEqual"
              and isinstance(stmt.value.func.value, ast.Name) and stmt.value.func.value.id == "self"):
            for expr in stmt.value.args[:2]:
                value = _value(expr, env, entry)
                if isinstance(value, WriterCall):
                    yield value
        elif not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)):
            return  # Fixtures modified by arbitrary setup code cannot be reconstructed.


def _test_file(path):
    p = PurePosixPath(path)
    return p.suffix == ".py" and (p.name.startswith("test_") or p.name.endswith("_test.py") or "tests" in p.parts)


def discover(root, base, head, changed, module, writer):
    paths = sorted(p for p in changed if _test_file(p))
    result, seen = [], set()
    stats = {"changed_test_files": len(paths), "parsed_files": 0, "changed_tests": 0, "skipped_files": 0}
    for path in paths[:32]:
        if path not in _files(root, head, path):
            continue
        size = int(git(root, "cat-file", "-s", f"{head}:{path}"))
        if size > 256 * 1024:
            stats["skipped_files"] += 1
            continue
        try:
            tree = ast.parse(git(root, "cat-file", "blob", f"{head}:{path}"), path)
        except (SyntaxError, ValueError):
            stats["skipped_files"] += 1
            continue
        stats["parsed_files"] += 1
        spans = _hunks(root, base, head, path)[1]
        env = {}
        for stmt in tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                _import(stmt, env)
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                env[stmt.targets[0].id] = _value(stmt.value, env, f"{module}.{writer}")
            for fn in (stmt.body if isinstance(stmt, ast.ClassDef) and not stmt.decorator_list else [stmt]):
                if not (isinstance(fn, ast.FunctionDef) and fn.name.startswith("test")
                        and any(lo <= fn.end_lineno and hi >= fn.lineno for lo, hi in spans)):
                    continue
                stats["changed_tests"] += 1
                if fn.decorator_list:
                    continue  # A decorator may skip, parameterize, or replace the test.
                local = env.copy()
                for arg in (*fn.args.args, *fn.args.posonlyargs, *fn.args.kwonlyargs, fn.args.vararg, fn.args.kwarg):
                    if arg:
                        local.pop(arg.arg, None)
                for call in _asserted_calls(fn.body, local, f"{module}.{writer}"):
                    recipe = _recipe(call, module)
                    if recipe is None:
                        continue
                    key = json.dumps(recipe, sort_keys=True)
                    if key not in seen:
                        seen.add(key)
                        result.append({**recipe, "test": {"file": path, "line": call.line, "function": fn.name}})
    stats["skipped_files"] += max(0, len(paths) - 32)
    stats["eligible_bindings"] = len(result)
    return result[:4], stats

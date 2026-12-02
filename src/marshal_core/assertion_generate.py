"""Construct bounded TOML edit checks from the setup of passing base pytest items."""
import ast
from collections import Counter, defaultdict
from copy import copy
import hashlib
import io
from pathlib import Path
import textwrap
import tokenize

HELPER = "_marshal_generated_toml_oracle"
EDITS = ("delete", "replace", "insert", "slice_delete")


def _receiver(expr):
    path = []
    while isinstance(expr, ast.Subscript):
        if not isinstance(expr.slice, ast.Constant) or type(expr.slice.value) not in (str, int):
            return None
        path.append(expr.slice.value)
        expr = expr.value
    if isinstance(expr, ast.Name):
        return expr.id, list(reversed(path))


def _recipe(fn):
    if not isinstance(fn, ast.FunctionDef):
        return None
    for decorator in fn.decorator_list:
        mark = decorator.func if isinstance(decorator, ast.Call) else decorator
        if not (isinstance(mark, ast.Attribute) and isinstance(mark.value, ast.Attribute)
                and mark.value.attr == "mark" and isinstance(mark.value.value, ast.Name)
                and mark.value.value.id == "pytest"):
            return None
    prefix, roots, receiver = [], set(), None
    comments = {}
    for stmt in fn.body:
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.Expr, ast.Delete, ast.AugAssign)):
            break
        prefix.append(stmt)
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for target in targets:
                if isinstance(target, ast.Name) and isinstance(stmt.value, ast.Call):
                    roots.add(target.id)
                    if receiver is None:
                        receiver = (target.id, [])
                elif isinstance(target, ast.Subscript):
                    ref = _receiver(target.value)
                    if ref and ref[0] in roots:
                        receiver = ref
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if isinstance(call.func, ast.Attribute):
                ref = _receiver(call.func.value)
                if ref and ref[0] in roots:
                    receiver = ref
                    if call.func.attr == "add_line" and call.args:
                        for kw in call.keywords:
                            if kw.arg == "comment" and isinstance(kw.value, ast.Constant) and type(kw.value.value) is str:
                                comments[(ref[0], tuple(ref[1]))] = kw.value.value
    if not receiver:
        return None
    name, path = receiver
    comment = comments.get((name, tuple(path)))
    finish = None
    last = prefix[-1]
    if isinstance(last, ast.Expr) and isinstance(last.value, ast.Call):
        call = last.value
        if (isinstance(call.func, ast.Attribute) and call.func.attr == "add_line"
                and _receiver(call.func.value) == receiver and not call.args
                and all(k.arg == "indent" and isinstance(k.value, ast.Constant)
                        and isinstance(k.value.value, str) for k in call.keywords)):
            finish = {k.arg: k.value.value for k in call.keywords}
            prefix.pop()
    return fn, prefix, name, path, comment, finish


def _overlay(entries, support, blobs):
    helper_file = HELPER + ".py"
    if helper_file in support or any(name.split("/")[-1] == helper_file for name in support):
        raise ValueError("generated helper collides with a test file")
    additions = defaultdict(lambda: defaultdict(list))
    functions_by_file = {}
    specs, skipped = {}, []
    for seed, definition in list(entries.items())[:4]:
        file, _, suffix = seed.partition("::")
        fn_path, bracket, parameter = suffix.partition("[")
        if file not in functions_by_file:
            functions_by_file[file] = {
                (n.name, n.end_lineno): n for n in ast.walk(ast.parse(blobs[support[file]], filename=file))
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
        recipe = _recipe(functions_by_file[file].get((fn_path.split("::")[-1], definition["end"])))
        if recipe is None:
            skipped.append(seed)
            continue
        fn, prefix, root, path, comment, finish = recipe
        prefix_name = "test_marshal_" + hashlib.sha256(seed.encode()).hexdigest()[:16]
        parent = seed[:len(file) + 2] + fn_path[:-len(fn.name)]
        # Copy the original signature, fixture declarations and decorators. Pytest
        # binds the very same parameter ID under the generated function's new name.
        for op in ("control", *(("comment_only",) if comment is not None else ()), *EDITS):
            clone = copy(fn)
            clone.name = prefix_name + "_" + op
            body = ast.parse(f"from {HELPER} import check as _marshal_check\n"
                             f"_marshal_check({root}, {path!r}, {op!r}, {comment!r}, {finish!r})").body
            clone.body = [*prefix, *body]
            key = parent + clone.name + bracket + parameter
            specs[key] = {"seed": seed, "operation": op, "root": root, "path": path,
                          "comment": comment, "finish": finish, "test_line": definition["line"]}
            additions[file][definition["end"]].append(ast.unparse(clone))
    overlay = {}
    for file, offsets in additions.items():
        raw = blobs[support[file]]
        encoding = tokenize.detect_encoding(io.BytesIO(raw).readline)[0]
        lines = raw.decode(encoding).splitlines(keepends=True)
        for end, functions in sorted(offsets.items(), reverse=True):
            seed = next(e for s, e in entries.items() if s.partition("::")[0] == file and e["end"] == end)
            first = lines[seed["line"] - 1]
            indent = first[:len(first) - len(first.lstrip())]
            block = "\n\n".join(textwrap.indent(s, indent) for s in functions)
            lines[end:end] = ["\n\n" + block + "\n"]
        overlay[file] = "".join(lines).encode(encoding, errors="backslashreplace")
    overlay[helper_file] = Path(__file__).with_name("toml_oracle.py").read_bytes()
    return overlay, specs, skipped


def generated_checks(entries, support, blobs, run_pair, observe, *, details):
    overlay, specs, skipped = _overlay(entries, support, blobs)
    report = {"format": "toml", "applicable_seeds": len({s["seed"] for s in specs.values()}),
              "skipped_seeds": skipped, "seeds_over_budget": max(0, len(entries) - 4), "generated": 0,
              "comparisons": {}, "findings": []}
    if not specs:
        return report
    runs = run_pair(overlay, list(specs))
    controls = {s["seed"]: node for node, s in specs.items() if s["operation"] == "control"}
    measured = {node: {side: observe(run, node) for side, run in runs.items()} for node in specs}
    candidates, rows = [], []
    for node, spec in specs.items():
        if spec["operation"] == "control":
            continue
        pair = measured[node]
        before, after = pair["base"], pair["head"]
        control = measured[controls[spec["seed"]]]
        if not all(o["status"] == "pass" for o in control.values()):
            label = "control_unavailable"
        elif before["status"] != "pass":
            label = "no_passing_base"
        elif after["status"] == "pass":
            label = "both_pass"
        elif not after.get("error", {}).get("toml_oracle") or after["status"] != "fail":
            label = "inconclusive"
        elif not before.get("starting_state") or any(
            o.get("starting_state") != before["starting_state"] for o in (after, *control.values())
        ):
            label = "different_starting_state"
        elif not (before["hits"] or after["hits"]):
            label = "unattributed_difference"
        else:
            label = "candidate"
        row = {**spec, "node": node, "comparison": label, **pair}
        rows.append(row)
        if label == "candidate":
            candidates.append(row)
    if candidates:
        retry_nodes = list(dict.fromkeys(n for r in candidates for n in (controls[r["seed"]], r["node"])))
        retries = run_pair(overlay, retry_nodes)
        for row in candidates:
            stable = all(observe(run, node) == measured[node][side] for side, run in retries.items()
                         for node in (controls[row["seed"]], row["node"]))
            row["comparison"] = "introduced_oracle_failure" if stable else "unstable"
            if stable:
                report["findings"].append(row)
    report.update(generated=len(rows), comparisons=dict(Counter(r["comparison"] for r in rows)),
                  session_errors={s: r["errors"] for s, r in runs.items() if r["errors"]})
    if details:
        report.update(cases=rows, controls={s: measured[n] for s, n in controls.items()})
    else:
        report["omitted_findings"] = max(0, len(report["findings"]) - 4)
        report["findings"] = report["findings"][:4]
    return report

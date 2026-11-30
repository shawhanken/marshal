"""Look up passing base test items for the Python functions touched by a diff."""
import ast
from collections import defaultdict
import io
import json
import tokenize
from pathlib import Path


def test_definitions(raw, path):
    encoding = tokenize.detect_encoding(io.BytesIO(raw).readline)[0]
    source = raw.decode(encoding)
    lines = source.splitlines()
    found = {}

    def visit(body, parents=()):
        for node in body:
            if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                visit(node.body, (*parents, node.name))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                selector = "::".join([path, *parents, node.name])
                found[selector] = {"line": start, "end": node.end_lineno,
                                   "source": "\n".join(lines[start - 1:node.end_lineno])}
    visit(ast.parse(source, filename=path).body)
    return found


def _owners(raw, ranges):
    """Map changed lines to the innermost function, including decorators."""
    names = defaultdict(list)
    owners = {}

    def visit(node, scope):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*scope, node.name)
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            is_function = not isinstance(node, ast.ClassDef)
            if is_function:
                names[scope].append(start)
            for lo, hi in ranges:
                for line in range(max(lo, start), min(hi, node.end_lineno) + 1):
                    owners[line] = (scope, start) if is_function else None
        for child in ast.iter_child_nodes(node):
            visit(child, scope)
    visit(ast.parse(raw), ())
    return names, {owner for owner in owners.values() if owner}


def _targets(subjects, blobs, spans):
    targets = set()
    for path, base_ranges in spans["base"].items():
        if path not in subjects["base"]:
            continue
        names, before = _owners(blobs[subjects["base"][path]], base_ranges)
        targets.update((path, start) for _, start in before)
        if path in subjects["head"]:
            # A pure insertion has no base-side hunk. Map its enclosing head
            # function back to an unambiguous definition in the base file.
            head_names, after = _owners(blobs[subjects["head"][path]], spans["head"][path])
            for scope, _ in after:
                if len(head_names[scope]) == 1 and len(names.get(scope, [])) == 1:
                    targets.add((path, names[scope][0]))
    return targets


def select_tests(filename, base, package, tests, subjects, support, blobs, spans, limit):
    path = Path(filename)
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("test graph exceeds 32 MiB")
    graph = json.loads(path.read_bytes())
    expected = dict(version=1, revision=base, package=package, tests=tests, status="passed")
    if not isinstance(graph, dict) or any(graph.get(k) != v for k, v in expected.items()):
        raise ValueError("test graph needs a passing capture at the exact base revision and requested scope")
    targets = _targets(subjects, blobs, spans)
    pool = graph["functions"]
    matching = {i for i, (name, line) in enumerate(pool) if (name, line) in targets}
    candidates, files, metadata = {}, {}, {}
    for node, (selector, edges) in graph["items"].items():
        covered = matching.intersection(edges)
        if not covered:
            continue
        file = selector.partition("::")[0]
        if file not in support or not file.startswith(tests + "/") or not file.endswith(".py"):
            continue
        if node != selector and not (node.startswith(selector + "[") and node.endswith("]")):
            continue
        if file not in files:
            files[file] = test_definitions(blobs[support[file]], file)
        if selector in files[file]:
            candidates[node] = (covered, selector, tuple(edges))
            metadata[node] = {**files[file][selector], "blob": support[file]}
    count = len(candidates)
    seen, selected_definitions, profiles = set(), set(), set()
    chosen, entries = [], {}
    while candidates and len(chosen) < limit:
        # Spend spare slots on distinct assertions and observed call sets before
        # taking more parameters from a definition that already has a representative.
        def rank(node):
            covered, selector, calls = candidates[node]
            return (-len(covered - seen), selector in selected_definitions, calls in profiles,
                    -len(covered), len(calls), node)
        node = min(candidates, key=rank)
        covered, selector, calls = candidates.pop(node)
        seen.update(covered)
        selected_definitions.add(selector)
        profiles.add(calls)
        entries[node] = metadata[node]
        chosen.append({"node": node, "functions": [pool[i] for i in sorted(covered)[:8]],
                       "matched_functions": len(covered)})
    return entries, {"revision": base, "indexed_items": len(graph["items"]), "changed_base_functions": len(targets),
                     "indexed_changed_functions": len(matching), "candidate_items": count,
                     "selected_changed_functions": len(seen), "selected": chosen}

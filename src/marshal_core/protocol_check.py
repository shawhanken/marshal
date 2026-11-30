"""Diff-triggered, bounded checks of coupled persistence operations."""
from collections import Counter, defaultdict
from itertools import combinations

from marshal_core.impact import (
    _cache, _cache_stats, _changed, _hunks, _prefix, _repo_root, _seeds, _snapshot, revision,
)


def _schedules(resources):
    """All shuffles of two completed saves by each of two writers, in program order."""
    mixed, serial, witnesses = 0, 0, {}
    for older_steps in combinations(range(4), 2):
        cursors = {"older": 0, "newer": 0}
        recovered, steps = {}, []
        for i in range(4):
            writer = "older" if i in older_steps else "newer"
            resource = resources[cursors[writer]]
            cursors[writer] += 1
            recovered[resource] = writer
            steps.append([writer, resource])
        if len(set(recovered.values())) > 1:
            mixed += 1
            witnesses.setdefault(tuple(recovered[r] for r in resources),
                                 {"steps": steps, "final": recovered})
        if older_steps in ((0, 1), (2, 3)):
            serial += int(len(set(recovered.values())) > 1)
    return {"schedules": 6, "mixed_schedules": mixed, "mixed_if_serialized": serial,
            "witnesses": list(witnesses.values())}


def _identity(node):
    return node["path"], node["symbol"]


def _anchors(graph, ranges):
    nodes = graph["nodes"]
    seeds, _ = _seeds(graph, ranges)
    touched = {k for k in seeds if not nodes[k]["test"] and nodes[k]["kind"] == "function_item"}
    anchors = defaultdict(list)
    for key in sorted(touched):
        n = nodes[key]
        writes = graph["protocols"].get(key, {}).get("writes", [])
        for w in writes:
            edited = next((max(lo, w["start"]) for lo, hi in ranges[n["path"]]
                           if w["start"] <= hi and w["end"] >= lo), None)
            if edited is not None:
                anchors[_identity(n)].append({"kind": "changed_write", "path": n["path"],
                                              "symbol": n["symbol"], "line": w["line"],
                                              "diff_line": edited})
    for src, dst, kind, line, _, _ in graph["edges"]:
        if src not in touched or kind != "call" or nodes[dst]["test"]:
            continue
        if not graph["protocols"].get(dst, {}).get("writes"):
            continue
        caller = nodes[src]
        spans = ranges[caller["path"]]
        edited = next((max(lo, caller["line"]) for lo, hi in spans
                       if caller["line"] <= hi and caller["end"] >= lo), None)
        direct = any(lo <= line <= hi for lo, hi in spans)
        anchors[_identity(nodes[dst])].append({
            "kind": "changed_call" if direct else "call_in_changed_function",
            "path": caller["path"], "symbol": caller["symbol"], "line": line,
            "diff_line": line if direct else edited,
        })
    return anchors


def _pairs(graph, candidates, anchors):
    pairs = {}
    duplicates = Counter(_identity(n) for n in graph["nodes"].values() if not n["test"])
    for writer_key, io in graph["protocols"].items():
        n = graph["nodes"][writer_key]
        identity = _identity(n)
        if identity not in candidates or n["test"] or duplicates[identity] != 1:
            continue
        writes = io["writes"]
        resources = tuple(w["resource"] for w in writes)
        if len(resources) != 2 or len(set(resources)) != 2:
            continue
        readers = []
        for key in graph["by_path"][n["path"]]:
            reader = graph["nodes"][key]
            other = graph["protocols"].get(key)
            if (not other or reader["test"] or key == writer_key or other["module"] != io["module"]
                    or duplicates[_identity(reader)] != 1):
                continue
            by_resource = {r["resource"]: r for r in reversed(other["reads"])}
            if all(r in by_resource for r in resources):
                readers.append({"symbol": reader["symbol"],
                                "reads": [by_resource[r] for r in resources]})
        if readers:
            origins = sorted(anchors.get(identity, []), key=lambda a: (
                a["kind"] == "call_in_changed_function", a["path"], a["line"]))
            pairs[(*identity, resources)] = {
                "writes": writes, "reader_count": len(readers), "readers": readers[:2],
                "anchor_count": len(origins), "anchors": origins[:3],
            }
    return pairs


def protocol_check(args):
    if not 1 <= args.limit <= 30:
        raise ValueError("--limit must be in 1..30")
    root, scope = _repo_root(args.repo_root), _prefix(args.scope)
    base, head = revision(root, args.base, allow_tree=True), revision(root, args.head)
    paths = [p for p in _changed(root, base, head)
             if p.endswith(".rs") and (not scope or p == scope or p.startswith(scope + "/"))]
    ranges = ({}, {})
    for path in paths:
        for side, spans in zip(ranges, _hunks(root, base, head, path)):
            side[path] = spans
    stats, rows = _cache_stats(), []
    if paths:
        with _cache(args.cache) as db:
            graphs = [_snapshot(root, ref, scope, db, stats) for ref in (base, head)]
        anchors = [_anchors(g, r) for g, r in zip(graphs, ranges)]
        candidates = anchors[0].keys() | anchors[1].keys()
        before, after = [_pairs(g, candidates, a) for g, a in zip(graphs, anchors)]
        ordered = sorted(before.keys() | after.keys(), key=lambda k: (k not in after, k in before, k))
        for key in ordered:
            # Comparing a counterpart can find another protocol even when only its
            # other revision was seeded. Emit only pairs reached on at least one side.
            left, right = before.get(key), after.get(key)
            if not any(v and v["anchor_count"] for v in (left, right)):
                continue
            path, writer, resources = key
            status = "both" if left and right else "base_only" if left else "head_only"
            rows.append({"path": path, "writer": writer, "observed": status,
                         "base": left, "head": right, "model": _schedules(resources)})
    return {"base": base, "head": head, "scope": scope, "changed_rust_files": len(paths),
            "rule": "two_resource_snapshot", "candidates": len(rows), "truncated": len(rows) > args.limit,
            "hypotheses": rows[:args.limit], "cache": stats,
            "assumptions": [
                "Both writers run to completion on the same two distinct resources. Each save atomically replaces one generation.",
                "There is no shared lock or transaction spanning both writers. Recovery reads after both complete.",
                "Check whether mixed generations violate the reader's contract and whether retry or reconciliation repairs them.",
            ],
            "coverage": "Two recognized top-level writes on Path/PathBuf parameters and a same-module, "
                        "same-file reader with matching parameter names. Seeds are changed write lines "
                        "or indexed direct calls in edited functions. Presence is compared by path, symbol "
                        "and ordered parameter names. Empty output does not establish correctness."}

"""Versioned Rust change-impact index. All source and manifests come from Git objects."""
from collections import Counter, defaultdict, deque
from contextlib import closing, contextmanager
import json
import os
import posixpath
from importlib.metadata import version
from itertools import chain as chain_iters
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import tomllib

# Bump when changing extraction or graph semantics; never mix analyzer generations.
VERSION = f"5.1:{version('tree-sitter')}:{version('tree-sitter-rust')}"
FLOW_VERSION = VERSION + ":flow3"


def git(root, *args, data=None):
    proc = subprocess.run(["git", "-C", root, *args], input=data, capture_output=True)
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors="replace").strip())
    return proc.stdout


def revision(root, ref, *, allow_tree=False):
    oid = git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{}").decode().strip()
    kind = git(root, "cat-file", "-t", oid).strip()
    if kind != b"commit" and not (allow_tree and kind == b"tree"):
        raise ValueError(f"unexpected object type for revision {ref!r}")
    return oid


def _objects(root, ids):
    # Stream batches to bound memory and amortize process start-up.
    for start in range(0, len(ids), 32):
        batch = ids[start:start + 32]
        raw = git(root, "cat-file", "--batch", data=("\n".join(batch) + "\n").encode())
        pos = 0
        for oid in batch:
            end = raw.index(b"\n", pos)
            actual, kind, size = raw[pos:end].split()
            if actual.decode() != oid or kind != b"blob":
                raise ValueError(f"unexpected git object for {oid}")
            pos = end + 1
            yield oid, raw[pos:pos + int(size)]
            pos += int(size) + 1


def _files(root, sha, prefix):
    pathspec = ["--", ":(literal)" + prefix] if prefix else []
    records = git(root, "ls-tree", "-r", "-z", sha, *pathspec)
    files = {}
    for rec in records.split(b"\0"):
        if rec:
            header, path = rec.split(b"\t", 1)
            mode, _, oid = header.split()
            if mode in (b"100644", b"100755"):
                files[os.fsdecode(path)] = oid.decode()
    return files


def _facts(db, root, files, stats, rebuild):
    from marshal_core.rust_index import rust_facts

    ids = {oid for path, oid in files.items() if path.endswith(".rs")}
    if rebuild:
        db.executemany("DELETE FROM rust_flow WHERE version=? AND oid=?",
                       ((FLOW_VERSION, oid) for oid in ids))
    facts = {}
    for oid in ([] if rebuild else sorted(ids)):
        row = db.execute("SELECT facts FROM rust_blob WHERE version=? AND oid=?",
                         (VERSION, oid)).fetchone()
        if row:
            facts[oid] = json.loads(row[0])
    missing = sorted(ids - facts.keys())
    for oid, data in _objects(root, missing):
        facts[oid] = rust_facts(data)
        db.execute("INSERT OR REPLACE INTO rust_blob VALUES (?,?,?)",
                   (VERSION, oid, json.dumps(facts[oid], separators=(",", ":"))))
    stats["parsed_blobs"] += len(missing)
    stats["reused_blobs"] += len(ids) - len(missing)
    return facts


def _libraries(root, files):
    manifests = {p: oid for p, oid in files.items() if PurePosixPath(p).name == "Cargo.toml"}
    blobs = dict(_objects(root, sorted(set(manifests.values()))))
    docs = {PurePosixPath(path).parent: tomllib.loads(blobs[oid].decode()) for path, oid in manifests.items()}
    roots, root_by_dir, binary_roots = {}, {}, defaultdict(set)
    for directory, manifest in docs.items():
        package = manifest.get("package", {}).get("name")
        if package:
            lib = manifest.get("lib", {})
            lib_path = str(directory / lib.get("path", "src/lib.rs"))
            roots[lib_path] = lib.get("name", package.replace("-", "_"))
            root_by_dir[directory] = lib_path
            bins = manifest.get("bin", [])
            for entry in bins:
                if "path" in entry:
                    binary_roots[directory].add(str(directory / entry["path"]))
            if manifest["package"].get("autobins", True) and not any(
                b.get("name") == package and "path" in b for b in bins
            ):
                binary_roots[directory].add(str(directory / "src/main.rs"))
    dependencies = {}
    for directory, lib_path in root_by_dir.items():
        manifest = docs[directory]
        workspace = manifest["package"].get("workspace")
        if workspace:
            workspace = PurePosixPath(posixpath.normpath(directory / workspace))
        else:
            workspace = next((d for d in (directory, *directory.parents) if "workspace" in docs.get(d, {})), None)
        shared = docs.get(workspace, {}).get("workspace", {}).get("dependencies", {})
        for alias, spec in manifest.get("dependencies", {}).items():
            base = directory
            if isinstance(spec, dict) and spec.get("workspace"):
                base, spec = workspace, shared.get(alias)
            if isinstance(spec, dict) and "path" in spec and base is not None:
                target = root_by_dir.get(PurePosixPath(posixpath.normpath(base / spec["path"])))
                if target in files:
                    name = alias.replace("-", "_") if "package" in spec else roots[target]
                    dependencies[lib_path, name] = target
                    for binary in binary_roots[directory]:
                        dependencies[binary, name] = target
        if lib_path in files:
            for binary in binary_roots[directory]:
                dependencies[binary, roots[lib_path]] = lib_path
    return roots, {path for group in binary_roots.values() for path in group}, dependencies


def _build(root, sha, prefix, db, stats, rebuild):
    from marshal_core.rust_modules import ModuleNames, library_modules

    files = _files(root, sha, prefix)
    facts = _facts(db, root, files, stats, rebuild)
    roots, binaries, dependencies = _libraries(root, files)
    modules = library_modules(sorted(set(roots) | binaries), files, facts)
    resolver = ModuleNames(modules, files, facts, dependencies)
    nodes, by_name, exported = {}, defaultdict(list), defaultdict(list)
    by_path = defaultdict(list)
    items, errors, protocols = {}, [], {}
    for path, oid in files.items():
        if not path.endswith(".rs"):
            continue
        by_path[path] = []
        if facts[oid]["parse_error"]:
            errors.append(path)
        for item in facts[oid]["items"]:
            symbol = "::".join([*item["scope"], item["name"]])
            key = f"{path}:{item['line']}:{symbol}"
            nodes[key] = {"path": path, "symbol": symbol, "line": item["line"], "end": item["end"],
                          "kind": item["kind"], "test": item["test"] or "/tests/" in "/" + path
                          or (path in modules and modules[path][2]),
                          "unresolved": item["unresolved"], "macros": item["macros"]}
            if "protocol_io" in item:
                protocols[key] = item["protocol_io"]
            by_path[path].append(key)
            by_name[path, symbol].append(key)
            if path in roots and not item["scope"]:
                exported[f"{roots[path]}::{symbol}"].append(key)
            resolver.register(path, item, key)
            items[key] = item
    edges = []
    for key, item in items.items():
        src = nodes[key]
        path = src["path"]
        scope = src["symbol"].split("::")[:-1]
        for kind, name, line, detail, excerpt in item["uses"]:
            if "::" in name:
                targets = exported.get(name, []) if path not in modules else []
                if not targets and name.startswith("crate::") and path in roots:
                    targets = by_name.get((path, name[7:]), [])
            else:
                targets = by_name.get((path, "::".join(scope + [name])), [])
                if not targets and not item["module"]:
                    targets = by_name.get((path, name), [])
            if not targets:
                targets = resolver.resolve(path, item, name)
            if kind == "method":
                # Type::factory(...).method() where the inherent factory explicitly
                # returns Self. Other receiver types require semantic analysis.
                if len(targets) == 1 and items[targets[0]]["returns_self"]:
                    factory = nodes[targets[0]]
                    method = factory["symbol"].rsplit("::", 1)[0] + "::" + detail
                    targets = [k for k in by_name.get((factory["path"], method), [])
                               if items[k].get("method")]
                else:
                    targets = []
                kind, detail = "call", ""
            expected = "struct_item" if kind == "construct" else "function_item"
            if len(targets) != 1 or nodes[targets[0]]["kind"] != expected:
                src["unresolved"] += 1
                continue
            edges.append([key, targets[0], kind, line, detail, excerpt])
    return {"nodes": nodes, "by_path": by_path, "edges": edges, "parse_errors": errors,
            "protocols": protocols}


def _snapshot(root, sha, prefix, db, stats, rebuild=False):
    key = (VERSION, sha, prefix)
    row = db.execute("SELECT graph FROM rust_snapshot WHERE version=? AND sha=? AND scope=?",
                     key).fetchone()
    if row and not rebuild:
        stats["snapshot_hits"] += 1
        return json.loads(row[0])
    graph = _build(root, sha, prefix, db, stats, rebuild)
    db.execute("INSERT INTO rust_snapshot VALUES (?,?,?,?) ON CONFLICT(version,sha,scope) "
               "DO UPDATE SET graph=excluded.graph", (*key, json.dumps(graph, separators=(",", ":"))))
    db.execute("INSERT INTO rust_revision(version,sha,scope) VALUES (?,?,?) "
               "ON CONFLICT(version,sha,scope) DO NOTHING", key)
    snapshot = _snapshot_id(db, key)
    db.execute("DELETE FROM rust_term WHERE snapshot=?", (snapshot,))
    db.execute("DELETE FROM rust_link WHERE snapshot=?", (snapshot,))
    db.executemany("INSERT INTO rust_term VALUES (?,?,?,?,?,?,?,?,?)",
                   ((snapshot, n["symbol"].rsplit("::", 1)[-1], k, n["path"], n["symbol"],
                     n["line"], n["end"], n["kind"], n["test"]) for k, n in graph["nodes"].items()))
    db.executemany("INSERT INTO rust_link VALUES (?,?,?,?,?,?,?)",
                   ((snapshot, *e) for e in graph["edges"]))
    return graph


def _snapshot_id(db, key):
    row = db.execute("SELECT id FROM rust_revision WHERE version=? AND sha=? AND scope=?", key).fetchone()
    return row[0] if row else None


def _changed(root, base, head):
    # No rename inference: a move naturally contributes old and new side seeds.
    raw = git(root, "diff", "--no-renames", "--name-only", "-z", base, head, "--")
    return [os.fsdecode(path) for path in raw.split(b"\0") if path]


def _hunks(root, base, head, path):
    raw = git(root, "diff", "--no-color", "--no-renames", "--no-ext-diff", "--no-textconv",
              "--unified=0", base, head, "--", ":(literal)" + path)
    sides = ([], [])
    for match in re.finditer(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", raw, re.M):
        for side, (start, size) in zip(sides, ((1, 2), (3, 4))):
            n = int(match[size] or 1)
            if n:
                side.append((int(match[start]), int(match[start]) + n - 1))
    return sides


def _seeds(graph, ranges):
    seeds = set()
    gaps = []
    for path, spans in ranges.items():
        items = graph["by_path"].get(path, [])
        for lo, hi in spans:
            covered = []
            for key in items:
                node = graph["nodes"][key]
                if node["line"] <= hi and node["end"] >= lo:
                    seeds.add(key)
                    covered.append((max(lo, node["line"]), min(hi, node["end"])))
            cursor = lo
            for left, right in sorted(covered):
                if left > cursor:
                    gaps.append([path, cursor, left - 1])
                cursor = max(cursor, right + 1)
            if cursor <= hi:
                gaps.append([path, cursor, hi])
    return sorted(seeds), gaps


def _round_robin(groups):
    active = deque(iter(group) for group in groups)
    while active:
        current = active.popleft()
        item = next(current, None)
        if item is not None:
            yield item
            active.append(current)


def _evidence(graph, ranges, budget):
    seeds, gaps = _seeds(graph, ranges)
    nodes = graph["nodes"]
    seeds.sort(key=lambda k: (nodes[k]["test"], nodes[k]["path"], nodes[k]["line"]))
    adjacency = defaultdict(list)
    for edge in graph["edges"]:
        src, dst = edge[:2]
        adjacency[src].append((dst, edge))
        if src != dst:
            adjacency[dst].append((src, edge))

    def neighbors(at, blocked):
        # Sample different relationships before repeated call sites or test fixtures.
        categories = defaultdict(list)
        seen = set()
        for other, edge in adjacency[at]:
            relation = (other, edge[2], edge[4])
            if other in blocked or relation in seen:
                continue
            seen.add(relation)
            category = (nodes[other]["test"], edge[2], edge[0] != at)
            categories[category].append((other, edge))
        return _round_robin(sorted(categories[c], key=lambda x: (x[0], x[1][3]))
                            for c in sorted(categories))

    def extend(seed, at, chain, blocked):
        for other, edge in neighbors(at, blocked):
            # Follow a directed chain forward or in reverse. Sharing a popular
            # utility does not establish a dependency between two callers.
            if chain and (chain[-1][1] == at) != (edge[0] == at):
                continue
            yield seed, other, chain + [edge]

    roots = seeds[:budget]

    def direct_paths(test):
        return _round_robin(extend(seed, seed, [], {seed}) for seed in roots
                            if nodes[seed]["test"] == test)

    direct = chain_iters(direct_paths(False), direct_paths(True))
    paths, emitted = [], set()

    def take(stream, count):
        taken = []
        for seed, other, chain in stream:
            identity = tuple(tuple(edge) for edge in chain)
            if identity in emitted:
                continue
            emitted.add(identity)
            taken.append((seed, other, chain))
            paths.append({"seed": seed, "edges": chain})
            if len(taken) >= count:
                break
        return taken

    first = take(direct, max(1, budget - budget // 3))
    if len(paths) < budget:
        second = _round_robin(extend(seed, at, chain, {seed, at}) for seed, at, chain in first)
        take(second, budget - len(paths))
    if len(paths) < budget:
        take(direct, budget - len(paths))
    references = set(roots)
    for path in paths:
        for src, dst, *_ in path["edges"]:
            references.update((src, dst))
    return {"changed_symbols": roots, "changed_symbol_count": len(seeds), "paths": paths,
            "locations": {key: nodes[key] for key in sorted(references)},
            "unmapped_lines": gaps[:budget], "unmapped_range_count": len(gaps),
            "parse_errors": graph["parse_errors"][:budget],
            "parse_error_count": len(graph["parse_errors"]),
            "path_budget_reached": len(paths) == budget}


def _prefix(value):
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("scope and focus must be repo-relative directories or files")
    return "" if str(path) == "." else str(path)


@contextmanager
def _cache(filename):
    path = Path(filename).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=120)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS rust_blob "
                   "(version, oid, facts, PRIMARY KEY(version,oid))")
        db.execute("CREATE TABLE IF NOT EXISTS rust_snapshot "
                   "(version, sha, scope, graph, PRIMARY KEY(version,sha,scope))")
        db.execute("CREATE TABLE IF NOT EXISTS rust_revision "
                   "(id INTEGER PRIMARY KEY, version, sha, scope, UNIQUE(version,sha,scope))")
        db.execute("CREATE TABLE IF NOT EXISTS rust_term "
                   "(snapshot, leaf, key, path, symbol, line, end, kind, test, PRIMARY KEY(snapshot,key))")
        db.execute("CREATE INDEX IF NOT EXISTS rust_leaf ON rust_term(snapshot,leaf)")
        db.execute("CREATE TABLE IF NOT EXISTS rust_link (snapshot,src,dst,kind,line,detail,excerpt)")
        db.execute("CREATE INDEX IF NOT EXISTS rust_incoming ON rust_link(snapshot,dst,kind)")
        db.execute("CREATE INDEX IF NOT EXISTS rust_outgoing ON rust_link(snapshot,src,kind)")
        db.execute("CREATE TABLE IF NOT EXISTS rust_flow (version,oid,line,symbol,sites,"
                   "PRIMARY KEY(version,oid,line,symbol))")
        yield db


def _cache_stats():
    return {"parsed_blobs": 0, "reused_blobs": 0, "snapshot_hits": 0}


def _repo_root(value):
    root = Path(value).resolve()
    if git(root, "rev-parse", "--show-prefix").strip():
        raise ValueError("--repo-root must be the checkout root; use --scope for a subdirectory")
    return root


def index_revision(a):
    root, scope = _repo_root(a.repo_root), _prefix(a.scope)
    sha = revision(root, a.head)
    stats = _cache_stats()
    with _cache(a.cache) as db:
        graph = _snapshot(root, sha, scope, db, stats, a.rebuild)
    return {"sha": sha, "scope": scope, "symbols": len(graph["nodes"]),
            "edges": len(graph["edges"]), "parse_errors": graph["parse_errors"], "cache": stats}


def _test_location(root, sha, graph, path, symbol):
    if path not in graph["by_path"]:
        return {"status": "outside_index"}
    lines = [graph["nodes"][key]["line"] for key in graph["by_path"][path]
             if graph["nodes"][key]["symbol"] == symbol]
    if lines:
        return {"status": "definition", "lines": lines}
    # Rust macros such as proptest! carry fn tokens that aren't function_item
    # AST nodes. Locate the spelling for the reviewer without claiming execution.
    leaf = re.escape(symbol.split("::")[-1].encode())
    pattern = re.compile(rb"^\s*(?:async\s+)?fn\s+" + leaf + rb"\s*[(<]")
    data = git(root, "cat-file", "blob", f"{sha}:{path}")
    lines = [i for i, line in enumerate(data.splitlines(), 1) if pattern.match(line)]
    return {"status": "text_candidate" if lines else "unlocated", "lines": lines}


def _pack_checks(repo, pack, scope, selected, snapshots, root, refs):
    relative = [str(PurePosixPath(p).relative_to(scope)) for p in selected]
    plan = {"repo": repo, "diff_paths": relative}
    checks = []
    for inv in pack.list_invariants(plan) if selected else []:
        check = {"id": inv.id, "spec": inv.spec_ref, "repo": inv.location_repo,
                 "path": inv.location_path, "test": inv.location_test}
        if inv.location_repo == repo:
            location = str(PurePosixPath(scope) / inv.location_path)
            check["test_locations"] = {
                side: _test_location(root, sha, graph, location, inv.location_test)
                for side, sha, graph in zip(("base", "head"), refs, snapshots)}
        else:
            check["test_locations"] = {"status": "external_repo"}
        checks.append(check)
    return {"repo": repo, "contracts": pack.contracts_hit(plan), "invariants": checks}


def impact(a, pack):
    scope, focus = _prefix(a.scope), _prefix(a.focus)
    if a.limit < 1:
        raise ValueError("--limit must be positive")
    root = _repo_root(a.repo_root)
    stats = _cache_stats()
    base, head = revision(root, a.base, allow_tree=True), revision(root, a.head)
    paths = _changed(root, base, head)
    focused = str(PurePosixPath(scope) / focus)
    selected = [p for p in paths if focused == "." or p == focused or p.startswith(focused + "/")]
    ranges = ({}, {})
    for path in selected:
        if path.endswith(".rs"):
            for side, spans in zip(ranges, _hunks(root, base, head, path)):
                side[path] = spans
    with _cache(a.cache) as db:
        snapshots = [_snapshot(root, sha, scope, db, stats) for sha in (base, head)]
    sides = [_evidence(graph, spans, a.limit) for graph, spans in zip(snapshots, ranges)]
    return {"base": base, "head": head, "scope": scope, "focus": focus, "cache": stats,
            "selected_files": selected, "outside_focus_count": len(paths) - len(selected),
            "unsupported_files": [p for p in selected if not p.endswith(".rs")],
            "base_evidence": sides[0], "head_evidence": sides[1],
            "current_pack": None if a.code_only else _pack_checks(
                a.repo, pack, scope, selected, snapshots, root, (base, head)),
            "edge_format": ["from", "to", "kind", "source_line", "result_field", "source_excerpt"],
            "coverage": "Rust syntax candidates within scope; no type checking, cfg selection, "
                        "macro expansion or general receiver type inference. "
                        "Pack checks are current recommendations, not historical execution evidence."}


def query_revision(a):
    """Answer one reviewer-selected navigation question at an immutable revision."""
    if not 1 <= a.limit <= 30:
        raise ValueError("--limit must be in 1..30")
    if a.relation == "member" and not a.member:
        raise ValueError("member queries require --member")
    if a.member and a.relation not in ("member", "state-flow"):
        raise ValueError("--member is available for member and state-flow queries")
    root = _repo_root(a.repo_root)
    sha = revision(root, a.head)
    scope = _prefix(a.scope)
    key = (VERSION, sha, scope)
    with _cache(a.cache) as db:
        snapshot = _snapshot_id(db, key)
        if snapshot is None:
            _snapshot(root, sha, scope, db, _cache_stats())
            snapshot = _snapshot_id(db, key)
        rows = db.execute("SELECT key,path,symbol,line,end,kind FROM rust_term WHERE snapshot=? AND leaf=? "
                          "ORDER BY key", (snapshot, a.symbol.rsplit("::", 1)[-1]))
        definitions = [r for r in rows if (not a.path or a.path == r[1])
                       and (r[2] == a.symbol or r[2].endswith("::" + a.symbol))]
        result = {"sha": sha, "symbol": a.symbol, "relation": a.relation,
                  "definitions_matched": len(definitions), "results": [], "truncated": False,
                  "coverage": "Rust syntax candidates; zero matches may require a source search."}
        if a.relation == "field-users" and definitions and all(r[5] != "function_item" for r in definitions):
            result["hint"] = "field-users takes the function producing the bound return value."
        if a.relation == "state-flow":
            result["coverage"] = ("Lexical binding sites and nearby syntax, not runtime order or reaching "
                                  "definitions. Field writers are direct self-field assignments in same-file "
                                  "inherent impls. Incoming calls use resolved direct sites only (up to 8 per "
                                  "definition). Dynamic dispatch, macros, aliases and other writers may be missing.")
            rows = _flow_rows(db, snapshot, root, sha, a.member, definitions, result)
        else:
            rows = _query_rows(db, snapshot, root, sha, a, definitions)
        for row in rows:
            if len(result["results"]) == a.limit:
                result["truncated"] = True
                break
            result["results"].append(row)
        return result


def _flow_rows(db, snapshot, root, sha, member, definitions, result):
    from functools import lru_cache
    from marshal_core.rust_flow import function_sites

    @lru_cache(maxsize=64)
    def blob(path):
        return git(root, "rev-parse", "--verify", f"{sha}:{path}").decode().strip()

    @lru_cache(maxsize=64)
    def sites(path, line, symbol):
        key = (FLOW_VERSION, blob(path), line, symbol)
        cached = db.execute("SELECT sites FROM rust_flow WHERE version=? AND oid=? AND line=? AND symbol=?",
                            key).fetchone()
        if cached:
            return json.loads(cached[0])
        rows = function_sites(git(root, "cat-file", "blob", key[1]), line, symbol)
        db.execute("INSERT OR IGNORE INTO rust_flow VALUES (?,?,?,?,?)",
                   (*key, json.dumps(rows, separators=(",", ":"))))
        return rows

    def located(row, path, symbol, direction):
        return {"path": path, "function": symbol, "direction": direction,
                **{k: v for k, v in row.items() if k not in ("terms", "bound_callable")}}

    for key, path, symbol, line, _, kind in definitions:
        if kind != "function_item":
            continue
        local = sites(path, line, symbol)
        rows = [r for r in local if r["bindings"] and (not member or member in r["terms"])]
        rows.sort(key=lambda r: (not r["field_writes"], not r["context"],
                                 r["kind"] != "assign", -len(r["bindings"]), r["line"]))
        # Only label a destination if the direct call and the resolved edge agree
        # unambiguously on the source line. Unresolved methods retain their spelling.
        outgoing = defaultdict(list)
        for at, dest, leaf in db.execute(
                "SELECT e.line,n.key,n.leaf FROM rust_link e JOIN rust_term n "
                "ON n.snapshot=e.snapshot AND n.key=e.dst WHERE e.snapshot=? AND e.src=? AND e.kind='call'",
                (snapshot, key)):
            outgoing[at, leaf].append(dest)
        occurrences = Counter(r["line"] for r in local if r["kind"] in ("method", "call"))

        def within():
            for r in rows:
                item = located(r, path, symbol, "within")
                match = (r["line"], r["target"].rsplit("::", 1)[-1])
                if (r["kind"] == "call" and not r["bound_callable"]
                        and occurrences[r["line"]] == 1 and len(outgoing[match]) == 1):
                    item["callee"] = outgoing[match][0]
                yield item

        incoming = db.execute(
            "SELECT DISTINCT n.path,n.symbol,n.line,e.line FROM rust_link e JOIN rust_term n "
            "ON n.snapshot=e.snapshot AND n.key=e.src WHERE e.snapshot=? AND e.dst=? AND e.kind='call' "
            "ORDER BY n.test,n.path,n.line,e.line LIMIT 9", (snapshot, key)).fetchall()
        if len(incoming) > 8:
            result["truncated"] = True

        def callers():
            for src_path, src_symbol, src_line, call_line in incoming[:8]:
                candidates = [r for r in sites(src_path, src_line, src_symbol)
                              if r["line"] == call_line and r["kind"] in ("method", "call")]
                if len(candidates) == 1:
                    site = candidates[0]
                    if (site["kind"] == "call" and not site["bound_callable"]
                            and site["target"].rsplit("::", 1)[-1] == symbol.rsplit("::", 1)[-1]
                            and (not member or member in site["terms"])):
                        yield {**located(site, src_path, src_symbol, "caller"), "callee": key}

        yield from _round_robin([within(), callers()])


def _query_rows(db, snapshot, root, sha, a, definitions):
    for key, path, symbol, line, end, kind in definitions:
        if a.relation in ("definition", "member"):
            if a.relation == "member" and kind not in ("struct_item", "enum_item"):
                continue
            data = git(root, "cat-file", "blob", f"{sha}:{path}")
            if a.relation == "definition":
                source = data.splitlines()[line-1:min(line+3, end)]
                yield {"path": path, "symbol": symbol, "line": line, "end": end,
                       "excerpt": "\n".join(s[:220].decode("utf-8", "replace") for s in source)}
            else:
                from marshal_core.rust_index import member_lines
                for row in member_lines(data, line, symbol.split("::")[-1], a.member):
                    yield {"path": path, "symbol": symbol, **row}
            continue
        endpoint = "src" if a.relation == "callees" else "dst"
        link = "field" if a.relation == "field-users" else "call"
        tests = " AND n.test=1" if a.relation == "tests" else ""
        rows = db.execute("SELECT e.src,e.dst,n.path,e.line,e.detail,e.excerpt FROM rust_link e "
                          "JOIN rust_term n ON n.snapshot=e.snapshot AND n.key=e.src "
                          f"WHERE e.snapshot=? AND e.{endpoint}=? AND e.kind=?{tests} ORDER BY e.rowid",
                          (snapshot, key, link))
        for src, dst, path, line, detail, excerpt in rows:
            yield {"from": src, "to": dst, "path": path, "line": line, "kind": link,
                   "field": detail, "excerpt": excerpt}

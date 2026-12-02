"""Replay the very same pytest behavior on two committed package revisions."""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from marshal_core.assertion_graph import select_tests, test_definitions
from marshal_core.behavior import _package
from marshal_core.impact import _changed, _files, _hunks, _objects, _prefix, _repo_root, git, revision


def _inside(path, directory):
    return path == directory or path.startswith(directory + "/")


def _snapshot(root, sha, package, tests, *, include_tests=True):
    # Tests nested in a package must come exclusively from the test revision.
    support = _files(root, sha, tests) if include_tests else {}
    for parent in PurePosixPath(tests).parents if include_tests else ():
        for filename in ("conftest.py", "__init__.py"):
            name = str(parent / filename)
            if filename == "conftest.py" or not _inside(name, package):
                support.update(_files(root, sha, name))
    subject = {p: oid for p, oid in _files(root, sha, package).items()
               if not _inside(p, tests) and PurePosixPath(p).name != "conftest.py"}
    if len(support) + len(subject) > 4096:
        raise ValueError("snapshot exceeds 4096 regular files; narrow the test scope")
    return subject, support


def _fixture_files(root, sha, path):
    record = git(root, "ls-tree", "-z", sha, "--", ":(literal)" + path)
    if not record:
        return {}
    header, name = record.rstrip(b"\0").split(b"\t", 1)
    mode, _, oid = header.split()
    if mode != b"160000" or os.fsdecode(name) != path:
        raise ValueError(f"expected a fixture submodule at {path}")
    if Path(os.fsdecode(git(root / path, "rev-parse", "--show-toplevel")).strip()).resolve() != root / path:
        raise ValueError(f"initialize the local fixture submodule at {path}")
    return {path + "/" + name: blob for name, blob in _files(root / path, oid.decode(), "").items()}


def _discover(root, revs, supports, blobs, paths, requested, limit):
    by_side = {key: {} for key in supports}
    selected = set(requested)
    gaps = []
    for path in sorted(paths):
        spans = {} if requested else dict(zip(revs, _hunks(root, revs["base"], revs["head"], path), strict=True))
        for side, files in supports.items():
            if path not in files:
                continue
            try:
                definitions = test_definitions(blobs[files[path]], path)
            except (SyntaxError, UnicodeError) as exc:
                gaps.append({"side": side, "path": path, "reason": str(exc)})
                continue
            for name, entry in definitions.items():
                by_side[side][name] = {**entry, "blob": files[path]}
                if not requested and any(lo <= entry["end"] and entry["line"] <= hi for lo, hi in spans[side]):
                    selected.add(name)
    missing = set(requested) - set().union(*by_side.values())
    if missing:
        raise ValueError(f"test definition not found in either Git snapshot: {sorted(missing)}")
    for side, entries in by_side.items():
        names = sorted(selected.intersection(entries))
        if len(names) > limit:
            gaps.append({"side": side, "omitted_definitions": len(names) - limit})
        by_side[side] = {name: entries[name] for name in names[:limit]}
    return by_side, gaps


def _run(files, blobs, package, module, spans, selectors, timeout, *, generated=False, consumer=None):
    entry = package if package.endswith(".py") else package + "/__init__.py"
    if entry not in files:
        return {"items": {}, "errors": ["package entry point absent at this revision"]}
    worker = Path(__file__).with_name("assertion_worker.py")
    with TemporaryDirectory(prefix="marshal-assertions-") as tmp:
        subject = work = Path(tmp) / "repo"
        trees = [(subject, files)]
        if consumer:
            work = Path(tmp) / "consumer"
            trees.append((work, consumer["files"]))
        for directory, contents in trees:
            for name, oid in contents.items():
                dest = directory / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(blobs[oid])
        output = Path(tmp) / "report.json"
        req = dict(package=package, module=module, spans=spans, selectors=list(selectors), generated=generated)
        if consumer:
            req.update(subject_root=str(subject), consumer_package=consumer["package"],
                       consumer_sources=[p for p in consumer["code"] if p.endswith(".py")],
                       provider_sources=[p for p in files if p.endswith(".py")])
        # Test output never enters the review payload. Disable host plugin auto-loading.
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        try:
            proc = subprocess.run([sys.executable, "-I", "-B", worker, output], cwd=work,
                                  input=json.dumps(req), text=True, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"items": {}, "errors": [f"pytest exceeded {timeout}s"]}
        if proc.returncode or not output.exists():
            return {"items": {}, "errors": [f"worker exited {proc.returncode}; check pytest and test dependencies"]}
        return json.loads(output.read_bytes())


def _observation(run, node):
    if run["errors"] or node not in run["items"]:
        return {"status": "unavailable"}
    item = run["items"][node]
    phases = item["phases"]
    status = "inconclusive"
    if phases.get("setup") == phases.get("teardown") == "passed":
        if phases.get("call") == "passed":
            status = "pass"
        elif phases.get("call") == "failed" and item.get("error", {}).get("phase") == "call":
            status = "fail"
    result = {"status": status, "hits": item["hits"]}
    if "consumer_calls" in item:
        result["consumer_calls"] = item["consumer_calls"]
    if "starting_state" in item:
        result["starting_state"] = item["starting_state"]
    if status == "inconclusive":
        result["phases"] = phases
    if "error" in item:
        result["error"] = item["error"]
    return result


def _direction(test_side, before, after):
    pair = before["status"], after["status"]
    if pair == ("pass", "pass"):
        return "both_pass"
    if pair == ("fail", "fail"):
        return "both_fail"
    if set(pair) != {"pass", "fail"}:
        return "inconclusive"
    if not before["hits"] and not after["hits"]:
        return "unattributed_difference"
    if test_side == "consumer" and not (before["consumer_calls"] or after["consumer_calls"]):
        return "unattributed_difference"
    if pair == ("pass", "fail"):
        return "head_test_regression" if test_side == "head" else "prior_contract_changed"
    return "head_contract_distinguishes" if test_side == "head" else "prior_test_now_passes"


def _consumer_snapshot(a, tests, provider_module):
    if not any((a.consumer_root, a.consumer_rev, a.consumer_package, a.consumer_support)):
        return None
    if not all((a.consumer_root, a.consumer_rev, a.consumer_package, a.test)):
        raise ValueError("consumer replay requires --consumer-root, --consumer-rev, --consumer-package and --test")
    if a.test_graph or a.test_file or a.generate or a.fixture_submodule:
        raise ValueError("consumer replay uses explicit tests and fixtures from the pinned consumer checkout")
    root = _repo_root(a.consumer_root)
    sha = revision(root, a.consumer_rev)
    package, module = _package(a.consumer_package)
    if module == provider_module or _inside(package, tests):
        raise ValueError("select distinct provider and consumer modules and a valid consumer test directory")
    code, support = _snapshot(root, sha, package, tests)
    files = {**code, **support}
    for name in a.consumer_support or ():
        path = _prefix(name)
        if not path or path != name:
            raise ValueError("--consumer-support must name a committed relative file or directory")
        extra = _files(root, sha, path)
        if not extra:
            raise ValueError(f"consumer support absent at the selected revision: {path}")
        files.update(extra)
    return {"root": root, "revision": sha, "package": package, "support": support, "code": code,
            "files": files}


def assertion_replay(a):
    if not 1 <= a.limit <= 32 or not 1 <= a.timeout <= 300:
        raise ValueError("limit must be 1..32 and timeout 1..300 seconds")
    root, tests = _repo_root(a.repo_root), _prefix(a.tests)
    package, module = _package(a.package)
    consumer = _consumer_snapshot(a, tests, module)
    if not tests or (not consumer and _inside(package, tests)):
        raise ValueError("--tests must name a test directory distinct from the production package")
    revs = {s: revision(root, getattr(a, s)) for s in ("base", "head")}
    changed = _changed(root, *revs.values())
    subjects, supports = {}, {}
    for side, sha in revs.items():
        if consumer:
            subjects[side] = _files(root, sha, package)
            if len(subjects[side]) + len(consumer["files"]) > 4096:
                raise ValueError("combined provider and consumer snapshot exceeds 4096 files")
        else:
            subjects[side], supports[side] = _snapshot(root, sha, package, tests, include_tests=side == "base" or not a.test_graph)
    sources = {root: {oid for files in (*subjects.values(), *supports.values()) for oid in files.values()}}
    if consumer:
        supports = {"consumer": consumer["support"]}
        sources.setdefault(consumer["root"], set()).update(consumer["files"].values())
    requested = set(a.test or [])
    if a.generate and not a.test_graph:
        raise ValueError("--generate requires an execution graph from the original base")
    if a.test_graph and (requested or a.test_file):
        raise ValueError("--test-graph selects base test items directly; omit --test and --test-file")
    if requested and a.test_file:
        raise ValueError("choose either explicit --test selectors or changed --test-file paths")
    paths = {name.partition("::")[0] for name in requested} or set(a.test_file or ())
    if any(not _inside(p, tests) or not p.endswith(".py") or p != _prefix(p) for p in paths):
        raise ValueError("test paths must be committed Python files under --tests")
    if not paths and not a.test_graph:
        paths = {p for p in changed if _inside(p, tests) and (
            PurePosixPath(p).match("test_*.py") or p.endswith("_test.py"))}
    missing_paths = paths - set().union(*supports.values())
    if missing_paths:
        raise ValueError(f"test file absent from both snapshots: {sorted(missing_paths)}")
    if len(paths) > 32:
        raise ValueError("more than 32 test files; narrow selection with --test-file or --test")
    for path in dict.fromkeys(a.fixture_submodule or []):
        if path != _prefix(path) or not path.startswith(tests + "/"):
            raise ValueError("fixture submodules must be within --tests")
        for side, sha in revs.items():
            if a.test_graph and side == "head":
                continue
            files = _fixture_files(root, sha, path)
            supports[side].update(files)
            sources.setdefault(root / path, set()).update(files.values())
            if len(supports[side]) + len(subjects[side]) > 4096:
                raise ValueError("snapshot including fixtures exceeds 4096 files")
    blobs = {}
    total = 0
    for source, oids in sources.items():
        missing = sorted(oids - blobs.keys())
        if not missing:
            continue
        sizes = git(source, "cat-file", "--batch-check=%(objectsize)", data="".join(s+"\n" for s in missing).encode())
        total += sum(map(int, sizes.splitlines()))
        if total > 32 * 1024 * 1024:
            raise ValueError("snapshot exceeds 32 MiB of unique blobs; narrow the test scope")
        blobs.update(_objects(source, missing))
    spans = {side: {} for side in revs}
    for path in changed:
        if path.endswith(".py") and any(path in files for files in subjects.values()):
            for side, ranges in zip(revs, _hunks(root, *revs.values(), path)):
                spans[side][path] = ranges
    graph = None
    if a.test_graph:
        entries, graph = select_tests(a.test_graph, revs["base"], package, tests, subjects,
                                      supports["base"], blobs, spans, a.limit)
        definitions, gaps = {"base": entries, "head": {}}, []
    else:
        definitions, gaps = _discover(root, revs, supports, blobs, paths, requested, a.limit)
    rows, sessions = [], []
    cache = {}

    def run_pair(test_side, selectors, retry=False):
        runs = {}
        for code_side in revs:
            files = subjects[code_side] if consumer else {**subjects[code_side], **supports[test_side]}
            key = code_side, tuple(sorted(files.items())), tuple(selectors), retry
            reused = key in cache
            start = monotonic()
            if not reused:
                cache[key] = _run(files, blobs, package, module, spans[code_side], selectors, a.timeout,
                                  consumer=consumer)
            runs[code_side] = run = cache[key]
            sessions.append({"tests": test_side, "code": code_side, "retry": retry,
                             "seconds": round(monotonic() - start, 4),
                             "reused": reused, "items": len(run["items"]), "errors": run["errors"]})
        return runs

    for side, entries in definitions.items():
        if not entries:
            continue
        runs = run_pair(side, entries)
        nodes = sorted(set().union(*(r["items"] for r in runs.values())))
        grouped = defaultdict(list)
        for node in nodes:
            # Parameter IDs can contain brackets. Match the entire definition prefix.
            name = next((s for s in entries if node == s or node.startswith(s + "[")), None)
            if name:
                grouped[name].append(node)
        retry_rows = []
        for name, definition in entries.items():
            for node in grouped[name] or [name]:
                pair = {s: _observation(run, node) for s, run in runs.items()}
                label = _direction(side, pair["base"], pair["head"])
                row = {"tests": side, "node": node, "blob": definition["blob"], "line": definition["line"],
                       "end": definition["end"], **pair, "comparison": label}
                rows.append(row)
                if {obs["status"] for obs in pair.values()} == {"pass", "fail"}:
                    row["source"] = definition["source"][:2400]
                    row["source_truncated"] = len(definition["source"]) > 2400
                    retry_rows.append(row)
        if retry_rows:
            check = run_pair(side, entries, retry=True)
            for row in retry_rows:
                row["reproduced"] = all(_observation(run, row["node"]) == row[s] for s, run in check.items())
                if not row["reproduced"]:
                    row["comparison"] = "unstable"
                    row["retry"] = {s: _observation(run, row["node"]) for s, run in check.items()}
    result = {"revisions": revs, "package": package, "tests": tests, "sessions": sessions, "gaps": gaps,
              "selected_definitions": {s: len({(node.partition("::")[0], e["line"]) for node, e in entries.items()})
                                       for s, entries in definitions.items()},
              "comparisons": dict(Counter(row["comparison"] for row in rows))}
    if graph is not None:
        result["test_graph"] = graph
    if consumer:
        result["consumer"] = {"root": str(consumer["root"]), "revision": consumer["revision"], "package": consumer["package"]}
        if a.consumer_support:
            result["consumer"]["support"] = a.consumer_support
    if a.generate:
        from marshal_core.assertion_generate import generated_checks

        def run_generated(overlay, selectors):
            pairs = {}
            generated_files = {name: "generated:" + name for name in overlay}
            material = {**blobs, **{generated_files[name]: raw for name, raw in overlay.items()}}
            for side in revs:
                files = {**subjects[side], **supports["base"], **generated_files}
                pairs[side] = _run(files, material, package, module, spans[side], selectors, a.timeout, generated=True)
            return pairs

        result["generated_checks"] = generated_checks(definitions["base"], supports["base"], blobs,
                                                      run_generated, _observation, details=a.details)
    if a.details:
        result["cases"] = rows
    else:
        examples = {}
        for row in rows:
            if row["comparison"] != "both_pass":
                key = (row["tests"], row["blob"], row["line"], row["comparison"])
                examples.setdefault(key, row)
        priority = ["prior_contract_changed", "head_test_regression", "head_contract_distinguishes",
                    "prior_test_now_passes", "unattributed_difference", "unstable", "both_fail", "inconclusive"]
        ranked = sorted(examples.values(), key=lambda row: priority.index(row["comparison"]))
        result["examples"] = ranked[:8]
        result["omitted_example_groups"] = max(0, len(ranked) - 8)
    return result

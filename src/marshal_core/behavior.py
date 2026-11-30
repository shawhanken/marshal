"""Replay a data round-trip contract at two pinned Python package revisions."""
import json
import math
from collections import Counter
from pathlib import Path, PurePosixPath
import subprocess
import sys
from tempfile import TemporaryDirectory

from marshal_core.impact import _changed, _files, _hunks, _objects, _prefix, _repo_root, revision
from marshal_core.behavior_bindings import discover, _test_file
from marshal_core.behavior_bank import load_bank


def _valid(value):
    if isinstance(value, list):
        return all(_valid(item) for item in value)
    if isinstance(value, dict):
        return all(_valid(item) for item in value.values())
    return type(value) in (str, bool) or (type(value) is int and -(2**63) <= value < 2**63) or (
        type(value) is float and math.isfinite(value))


def _suite(path):
    data = json.loads(Path(path).read_bytes())
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or data.get("reader") not in ("toml", "json")):
        raise ValueError("expected a version 1 suite with a toml or json reader")
    cases = data.get("cases")
    if not isinstance(cases, list) or not 1 <= len(cases) <= 64:
        raise ValueError("a suite requires 1 to 64 cases")
    ids = set()
    for c in cases:
        if not isinstance(c, dict) or not isinstance(c.get("id"), str) or not c["id"] or c["id"] in ids:
            raise ValueError("each case needs a unique, nonempty id")
        if not isinstance(c.get("input"), dict) or not _valid(c["input"]):
            raise ValueError(f"{c['id']}: expected a mapping of supported scalar, list or table values")
        ids.add(c["id"])
    return data


def _side(root, sha, package, payload):
    files = _files(root, sha, package)
    files = {name: oid for name, oid in files.items() if name.endswith(".py")}
    if package + "/__init__.py" not in files and package not in files:
        return {"error": "Python package or module absent at this revision"}
    helpers = {}
    for recipe in payload.get("bindings", []):
        slot = recipe["slot"]
        if slot and slot["type"] == "str_subclass":
            name = slot["file"]
            oid = files.get(name) or _files(root, sha, name).get(name)
            if oid == slot["blob"]:
                files[name] = helpers[name] = oid
    payload = {**payload, "helpers": helpers}
    by_oid = {}
    for name, oid in files.items():
        by_oid.setdefault(oid, []).append(name)
    with TemporaryDirectory(prefix="marshal-behavior-") as tmp:
        work = Path(tmp)
        for oid, raw in _objects(root, sorted(by_oid)):
            for name in by_oid[oid]:
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
        worker = Path(__file__).with_name("behavior_worker.py")
        try:
            proc = subprocess.run([sys.executable, "-I", "-S", "-B", str(worker)], cwd=work,
                                  input=json.dumps(payload), capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            return {"error": "writer timed out"}
        if proc.returncode:
            return {"error": f"worker exited {proc.returncode}: {proc.stderr[-400:]}"}
        try:
            return json.loads(proc.stdout)
        except ValueError:
            return {"error": "worker returned invalid JSON"}


def _package(value):
    package = _prefix(value)
    name = PurePosixPath(package).name
    module = name.removesuffix(".py")
    if not module.isidentifier() or name not in (module, module + ".py"):
        raise ValueError("--package must name an importable Python directory or .py module")
    return package, module


def _binding_evidence(recipe, before, after, targets, defaults):
    controls = {k: side.get("control", {"error": side.get("error", "binding unavailable")})
                for k, side in (("base", before), ("head", after))}
    row = {**recipe, "control": controls, "variants": len(after.get("variants", [])),
           "truncated": any(side.get("truncated") for side in (before, after))}
    counts, reached, examples = Counter(), {}, []
    base = {(v["id"], v.get("value")): v for v in before.get("variants", [])}

    def new_hits(observation):
        result = []
        for hit in observation.get("changed_functions", []):
            key = hit["file"], hit["definition_line"]
            if key in targets:
                reached.setdefault(key, hit)
                result.append(hit)
        return result

    new_hits(controls["head"])
    for trial in after.get("variants", []):
        prior = base.get((trial["id"], trial.get("value")), {})
        old, new = prior.get("outcome"), trial.get("outcome")
        comparison = _COMPARISONS.get((old, new), "head_failure_uncompared" if new == "fail" else "inconclusive")
        counts[comparison] += 1
        hits = new_hits(trial)
        if new == "fail":
            example = {k: trial[k] for k in ("id", "value", "observed", "exception") if k in trial}
            examples.append({**example, "comparison": comparison, "default_comparison": defaults[trial["id"]],
                             "newly_reached": hits})
    examples.sort(key=lambda e: (not e["newly_reached"], e["comparison"] != "introduced"))
    return {**row, "newly_reached": list(reached.values()), "comparisons": dict(counts),
            "head_failures": len(examples), "failure_examples": examples[:3]}


def _confirm_failure(root, head, payload, recipe, example):
    source = next(c for c in payload["suite"]["cases"] if c["id"] == example["id"])
    if recipe["slot"]:
        source = {**source, "input": {"value": example["value"]}}
    req = {**payload, "bindings": [recipe], "suite": {**payload["suite"], "cases": [source]}}
    result = _side(root, head, req["package"], req)
    if "bindings" not in result:
        return {"status": "unavailable", "reason": result["error"]}
    trial = next(iter(result["bindings"][0].get("variants", [])), {})
    same = (trial.get("outcome") == "fail"
            and all(trial.get(k) == example.get(k) for k in ("exception", "observed"))
            and all(hit in trial["changed_functions"] for hit in example["newly_reached"]))
    return {"status": "reproduced" if same else "not_reproduced", "id": source["id"]}


def _replay_bindings(root, base, head, payloads, recipes, targets, defaults, *, recorded=False):
    if not recipes:
        return []
    replay = [_side(root, sha, req["package"], {**req, "bindings": recipes, "skip_defaults": recorded})
              for sha, req in zip((base, head), payloads)]
    results = []
    for index, recipe in enumerate(recipes):
        pair = [s["bindings"][index] if "bindings" in s else s for s in replay]
        evidence = _binding_evidence(recipe, *pair, targets, defaults)
        if recorded:
            before, after = (evidence["control"][side].get("outcome") for side in ("base", "head"))
            evidence["control_comparison"] = _COMPARISONS.get((before, after), "inconclusive")
            if after == "fail" and before != "fail":
                req = {**payloads[1], "bindings": [recipe], "suite": {**payloads[1]["suite"], "cases": []}}
                retry = _side(root, head, req["package"], req)
                repeat = retry.get("bindings", [{}])[0].get("control", {})
                evidence["fresh_control_reproduced"] = repeat == evidence["control"]["head"]
        examples = evidence["failure_examples"]
        if examples and (recorded or examples[0]["newly_reached"]):
            evidence["fresh_head_replay"] = _confirm_failure(root, head, payloads[1], recipe, examples[0])
        results.append(evidence)
    return results


_COMPARISONS = {("pass", "pass"): "both_pass", ("fail", "fail"): "both_fail",
                ("pass", "fail"): "introduced", ("fail", "pass"): "fixed"}


def behavior_replay(args):
    root = _repo_root(args.repo_root)
    old = _package(getattr(args, "base_package", None) or args.package)
    new = _package(args.package)
    learn = getattr(args, "learn_bindings", False)
    bank = getattr(args, "call_bank", None)
    if (learn or bank) and (args.factory or getattr(args, "adapter", None)):
        raise ValueError("automatic bindings require the public writer without a manual factory or adapter")
    if not args.writer.isidentifier() or (args.factory and not args.factory.isidentifier()):
        raise ValueError("writer and factory must be simple module attributes")
    adapter = getattr(args, "adapter", None)
    if adapter:
        if args.factory or args.writer != "dumps":
            raise ValueError("an adapter supplies both the writer and its input construction")
        # Pin the adapter's contents once for both sides, even if a file changes mid-run.
        adapter = Path(adapter).read_text(encoding="utf-8")
    suite = _suite(args.suite)
    base, head = (revision(root, ref) for ref in (args.base, args.head))
    if bank:
        records, provenance = load_bank(bank, root, base, head, new[1], args.writer, suite["reader"])
    packages = {old[0], new[0]}
    changed = _changed(root, base, head)
    paths = [p for p in changed if any(p == pkg or p.startswith(pkg + "/") for pkg in packages)]
    report = {"base": base, "head": head, "package": new[0], "base_package": old[0],
              "changed_paths": paths, "cases": []}
    if not paths:
        return {**report, "status": "not_triggered"}
    ranges = {p: _hunks(root, base, head, p) for p in paths if p.endswith(".py")}
    sides, payloads = [], []
    for i, (sha, (package, module)) in enumerate(((base, old), (head, new))):
        payload = dict(suite=suite, module=module, package=package, writer=args.writer,
                       factory=args.factory, adapter=adapter, find_gaps=bool(learn or bank) and i == 1,
                       ranges={p: spans[i] for p, spans in ranges.items()})
        payloads.append(payload)
        sides.append(_side(root, sha, package, payload))
    entry = {label: {"status": "ready"} if "cases" in side else {"status": "unavailable", **side}
             for label, side in zip(("base", "head"), sides)}
    for bad, good, kind in (("head", "base", "introduced"), ("base", "head", "fixed")):
        if entry[bad].get("kind") == "source_syntax_error" and entry[good]["status"] == "ready":
            entry["syntax_change"] = kind
    report["entrypoint"] = entry
    report["coverage"] = {label: side.get("coverage") for label, side in zip(("base", "head"), sides)}
    for ident in (c["id"] for c in suite["cases"]):
        before, after = (s if "error" in s else s["cases"][ident] for s in sides)
        comparison = "inconclusive"
        if "error" not in before and "error" not in after:
            comparison = _COMPARISONS[before["outcome"], after["outcome"]]
        report["cases"].append({"id": ident, "comparison": comparison,
                                "base": {"entrypoint_unavailable": True} if "error" in sides[0] else before,
                                "head": {"entrypoint_unavailable": True} if "error" in sides[1] else after})
    report["status"] = "inconclusive" if any(c["comparison"] == "inconclusive" for c in report["cases"]) else "tested"
    if learn or bank:
        targets = {(f["file"], f["line"]) for f in sides[1].get("binding_targets", []) if not _test_file(f["file"])}
        defaults = {c["id"]: c["comparison"] for c in report["cases"]}
    if learn:
        extra = {"status": "no_unobserved_function" if "cases" in sides[1] else "head_unavailable", "bindings": []}
        if targets:
            recipes, stats = discover(root, base, head, changed, new[1], args.writer)
            extra.update(status="no_supported_test_call", **stats)
            if recipes:
                extra["bindings"] = _replay_bindings(root, base, head, payloads, recipes, targets, defaults)
                extra["status"] = "attempted"
        report["learned_bindings"] = extra
    if bank:
        report["recorded_calls"] = {**provenance, "bindings": _replay_bindings(
            root, base, head, payloads, records, targets, defaults, recorded=True)}
    return report

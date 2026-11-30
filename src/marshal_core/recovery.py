"""Run a repository's recovery assertions across a diff at observed process-exit boundaries."""
from collections import defaultdict, deque
from functools import lru_cache
import json
import os
from pathlib import Path, PurePosixPath
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import tomllib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from marshal_core.impact import (
    _cache, _cache_stats, _changed, _hunks, _prefix, _repo_root, _seeds, _snapshot, git, revision,
)


class RustEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    scope: str
    path: str
    symbol: str = Field(min_length=1)


class Property(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}$")
    watch: list[str] = Field(default_factory=list)
    rust_entry: RustEntry | None = None
    expect: dict[str, bool | int | str] = Field(min_length=1)


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: Literal[1]
    property: list[Property] = Field(min_length=1)


def _relative(path):
    if (not path or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
            or any(c in path for c in "*?[]\0")):
        raise ValueError(f"expected a literal repo-relative path, got {path!r}")
    return str(PurePosixPath(path))


def _contract(root, sha, path):
    raw = git(root, "cat-file", "blob", f"{sha}:{path}")
    contract = Contract.model_validate(tomllib.loads(raw.decode()))
    if len({p.id for p in contract.property}) != len(contract.property):
        raise ValueError("duplicate recovery property id")
    for prop in contract.property:
        prop.watch = [_relative(w) for w in prop.watch]
        if not prop.watch and not prop.rust_entry:
            raise ValueError(f"{prop.id} requires watch paths or a Rust entry")
        if entry := prop.rust_entry:
            entry.scope = _prefix(entry.scope)
            entry.path = _relative(entry.path)
            if entry.scope and not entry.path.startswith(entry.scope + "/"):
                raise ValueError(f"{entry.path} is outside Rust scope {entry.scope}")
    return contract


def _entry_hit(graph, entry, ranges):
    """Look along callers and callees separately so unrelated siblings stay outside the closure."""
    nodes = graph["nodes"]
    roots = [k for k in graph["by_path"].get(entry.path, []) if nodes[k]["symbol"] == entry.symbol
             and nodes[k]["kind"] == "function_item" and not nodes[k]["test"]]
    if len(roots) != 1:
        return {"reason": "entry_unresolved", "matches": len(roots)}
    if any(p in ranges for p in graph["parse_errors"]):
        return {"reason": "changed_file_parse_error"}
    root, = roots
    seeds, _ = _seeds(graph, ranges)
    changed = set(seeds)
    outgoing, incoming = defaultdict(list), defaultdict(list)
    for src, dst, kind, *_ in graph["edges"]:
        if kind == "call":
            outgoing[src].append(dst)
            incoming[dst].append(src)
    for direction, edges in (("callees", outgoing), ("callers", incoming)):
        todo, parent = deque([root]), {root: None}
        while todo:
            at = todo.popleft()
            if at in changed:
                path = nodes[at]["path"]
                chain = []
                while at is not None:
                    chain.append(at)
                    at = parent[at]
                return {"reason": direction, "changed_path": path, "entry_to_change": chain[::-1]}
            for nxt in edges[at]:
                if nxt not in parent:
                    parent[nxt] = at
                    todo.append(nxt)
    return None


class ProbeError(ValueError):
    """The driver did not provide the evidence required for this trial."""


def _invoke(command, args, env, cwd, code=0, timeout=15):
    with TemporaryFile() as output, TemporaryFile() as errors:
        try:
            with subprocess.Popen([*command, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                  stdout=output, stderr=errors, start_new_session=os.name == "posix") as proc:
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                    raise
        except (subprocess.TimeoutExpired, OSError) as e:
            raise ProbeError(f"{args[0]}: {e}") from e
        if proc.returncode != code:
            errors.seek(max(0, errors.tell() - 600))
            tail = errors.read().decode(errors="replace").strip()
            raise ProbeError(f"{args[0]} returned {proc.returncode}, expected {code}: {tail}")
        if output.tell() > 128 * 1024:
            raise ProbeError(f"{args[0]} output exceeds 128 KiB")
        output.seek(0)
        return output.read()


def _json(raw):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError) as e:
        raise ProbeError("invalid probe JSON") from e


def _trial(command, env, directory, prop, cut, reference):
    directory.mkdir()
    raw = _invoke(command, ["exercise", str(cut)], env, directory, code=86 if cut else 0)
    steps = [_json(line) for line in raw.splitlines()]
    if not steps or any(type(step) is not str or not step.strip() for step in steps):
        raise ProbeError("exercise must emit nonempty checkpoint names as JSON lines")
    if cut and steps != reference[:cut]:
        raise ProbeError(f"cut {cut} did not reproduce the control trace prefix")
    observations = _json(_invoke(command, ["recover"], env, directory))
    if type(observations) is not dict:
        raise ProbeError("recover must return a JSON object")
    for name, expected in prop.expect.items():
        if type(observations.get(name)) is not type(expected):
            raise ProbeError(f"missing or wrongly typed recovery observation {name!r}")
    return steps, {name: observations[name] for name in prop.expect}


def _check_side(command, root, sha, prop, max_cuts):
    result = {"status": "inconclusive", "tested_cuts": 0, "violating_cuts": 0}
    with TemporaryDirectory(prefix="marshal-recovery-") as tmp:
        work = Path(tmp)
        build = work / "build"
        build.mkdir()
        env = {**os.environ, "MARSHAL_REPO_ROOT": str(root), "MARSHAL_REVISION": sha,
               "MARSHAL_PROPERTY": prop.id, "MARSHAL_BUILD": str(build)}
        try:
            _invoke(command, ["prepare"], env, build, timeout=120)
            steps, control = _trial(command, env, work / "control", prop, 0, [])
            result.update(checkpoints=steps, control=control)
            tested = [k for k, v in prop.expect.items() if control[k] == v]
            result["control_mismatches"] = {k: control[k] for k in prop.expect if k not in tested}
            result["tested_assertions"] = tested
            if not tested:
                raise ProbeError("no assertion has a passing uninterrupted control")
            if len(steps) > max_cuts:
                raise ProbeError(f"{len(steps)} observed checkpoints exceed --max-cuts={max_cuts}")
            for cut in range(1, len(steps) + 1):
                _, observed = _trial(command, env, work / f"cut-{cut}", prop, cut, steps)
                result["tested_cuts"] += 1
                failed = [k for k in tested if observed[k] != prop.expect[k]]
                if failed:
                    result["violating_cuts"] += 1
                    if "witness" not in result:
                        result["witness"] = {"cut": cut, "steps": steps[:cut],
                                             "failed": failed, "observed": observed}
        except ProbeError as e:
            result["error"] = str(e)
        if result["violating_cuts"]:
            result["status"] = "violated"
        elif "error" not in result and not result["control_mismatches"]:
            result["status"] = "satisfied_at_tested_cuts"
    return result


def recovery_check(args):
    if not 1 <= args.max_cuts <= 128:
        raise ValueError("--max-cuts must be in 1..128")
    root = _repo_root(args.repo_root)
    base, head = (revision(root, ref) for ref in (args.base, args.head))
    source = revision(root, args.contract_ref) if args.contract_ref else base
    path = _relative(args.contract)
    contract = _contract(root, source, path)
    changed = _changed(root, base, head)

    @lru_cache(maxsize=2)
    def snapshot(sha, scope):
        with _cache(args.cache) as db:
            return _snapshot(root, sha, scope, db, _cache_stats())

    @lru_cache(maxsize=None)
    def hunks(filename):
        return _hunks(root, base, head, filename)

    program = Path(args.driver).resolve()
    cmd = [sys.executable, str(program)] if program.suffix == ".py" else [str(program)]
    rows = []
    for prop in contract.property:
        hits = [p for p in changed if p == path or any(
            w == "." or p == w or p.startswith(w + "/") for w in prop.watch)]
        row = {"id": prop.id, "expected": prop.expect, "changed_paths": hits}
        anchors = {}
        if not hits and (entry := prop.rust_entry):
            files = [p for p in changed if p.endswith(".rs") and
                     (not entry.scope or p.startswith(entry.scope + "/"))]
            if files:
                for i, (side, sha) in enumerate((("base", base), ("head", head))):
                    ranges = {p: hunks(p)[i] for p in files}
                    if match := _entry_hit(snapshot(sha, entry.scope), entry, ranges):
                        anchors[side] = match
                        hits.extend([match["changed_path"]] if "changed_path" in match else files)
            row["graph_triggers"] = anchors
            row["changed_paths"] = sorted(set(hits))
        if hits or anchors:
            before, after = [_check_side(cmd, root, sha, prop, args.max_cuts) for sha in (base, head)]
            row.update(base=before, head=after)
            if "inconclusive" in (before["status"], after["status"]):
                row["comparison"] = "inconclusive"
            elif before["status"] == after["status"]:
                row["comparison"] = "both_violated" if "witness" in before else "both_satisfied"
            else:
                row["comparison"] = "head_only_violation" if "witness" in after else "base_only_violation"
        else:
            row["comparison"] = "not_triggered"
        rows.append(row)
    return {"base": base, "head": head, "contract_revision": source, "contract_path": path,
            "contract_changed": path in changed, "properties": rows}

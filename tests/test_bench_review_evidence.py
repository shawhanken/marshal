import hashlib
import json
from pathlib import Path
import subprocess
import sys


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_review_evidence.py"


def test_trial_binds_evidence_to_revision_and_freezes_decisions(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True)

    def commit():
        git("add", "lib.rs")
        git("-c", "user.email=test@example.test", "-c", "user.name=Test", "commit", "-qm", "revision")
        return git("rev-parse", "HEAD").strip()

    git("init", "-q")
    source = repo / "lib.rs"
    source.write_text("fn save() {}\n")
    base = commit()
    source.write_text("fn save() {}\nfn retry() { save(); }\n")
    head = commit()
    diff = git("diff", "--no-ext-diff", "--no-color", "--no-textconv", "--unified=4", base, head, "--")
    source.write_text("// uncommitted\n")
    manifest = {"p1": {"repo": str(repo), "scope": ".", "base": base, "head": head,
                       "diff_sha256": hashlib.sha256(diff.encode()).hexdigest(), "parts": 1}}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))

    def run(*args, data=None, ok=True):
        result = subprocess.run([sys.executable, SCRIPT, tmp_path, "E", "p1", *args],
                                text=True, input=json.dumps(data), capture_output=True)
        assert (result.returncode == 0) == ok, result.stderr
        return result.stdout

    run("plan", data=[], ok=False)
    assert diff in run("diff", "0")
    run("query", "-", "head", "callers", "save", ok=False)
    run("plan", data=[{"scenario": "Retry could save twice.", "check": "Inspect direct callers."}])
    run("read", "Q1", "head", "lib.rs", "1", ok=False)
    assert "retry" in run("query", "Q1", "head", "callers", "save")
    run("shift", "L1", "refuted", "The only caller saves once.")
    run("shift", "L1", "refuted", "Duplicate assessment", ok=False)
    assert "Lookup failed" in run("read", "Q1", "head", "absent.rs", "1")
    run("submit", data={"findings": [], "effects": {}}, ok=False)
    run("submit", data={"findings": [], "effects": {"L1": {"effect": "refuted", "reason": "lib.rs:2"},
                                                      "L2": {"effect": "none", "reason": "missing file"}}})
    run("read", "-", "head", "lib.rs", "1", ok=False)
    events = [json.loads(line) for line in (tmp_path / "p1-E.jsonl").read_text().splitlines()]
    assert [e["op"] for e in events] == ["diff", "plan", "query", "shift", "read", "submit"]
    assert events[2]["sha"] == head and events[4]["error"]

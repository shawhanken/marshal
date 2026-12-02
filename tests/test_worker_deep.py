import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from marshal_core.knowledge.store import Store
from marshal_core.worker import (
    DeepReviewError,
    VERDICT_FILE,
    _deep_worktree,
    _invoke_claude,
    _parse_verdict,
    _run_deep,
    run_once,
)
from marshal_pack_cowboy.pack import CowboyPack


def _write(tmp_path, obj):
    p = tmp_path / VERDICT_FILE
    p.write_text(json.dumps(obj))
    return str(p)


def test_parse_verdict_valid(tmp_path):
    path = _write(tmp_path, {"verdict": "needs_human", "summary": "s",
                             "findings": ["f1"], "invariants_run": 5, "invariants_pass": 5})
    v = _parse_verdict(path)
    assert v["verdict"] == "needs_human"
    assert v["findings"] == ["f1"]


def test_parse_verdict_missing_file_raises(tmp_path):
    with pytest.raises(DeepReviewError, match="not written"):
        _parse_verdict(str(tmp_path / VERDICT_FILE))


def test_parse_verdict_bad_json_raises(tmp_path):
    p = tmp_path / VERDICT_FILE
    p.write_text("{not json")
    with pytest.raises(DeepReviewError, match="unparseable"):
        _parse_verdict(str(p))


def test_parse_verdict_invalid_verdict_value_raises(tmp_path):
    path = _write(tmp_path, {"verdict": "lgtm"})
    with pytest.raises(DeepReviewError, match="invalid verdict"):
        _parse_verdict(path)


def _make_repo(path):
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)
    (path / "f.txt").write_text("hi")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)
    sha = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    return sha


def test_deep_worktree_creates_and_tears_down(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    sha = _make_repo(ws / "node")
    monkeypatch.setenv("MARSHAL_WORKSPACE", str(ws))
    # Use a stable non-/tmp path for worktrees (default ~/.marshal/worktrees)
    wt_base = tmp_path / "stable_wts"
    wt_base.mkdir()
    monkeypatch.setenv("MARSHAL_WORKTREE_BASE", str(wt_base))

    seen = {}
    with _deep_worktree("node", sha) as wt:
        seen["wt"] = wt
        assert os.path.isdir(wt)
        assert os.path.exists(os.path.join(wt, "f.txt"))  # checked out at the ref
        assert str(wt_base) in wt                          # uses the configured base
    assert not os.path.isdir(seen["wt"])


def test_deep_worktree_self_heals_stale_path(tmp_path, monkeypatch):
    from marshal_core.worker import _worktree_path
    ws = tmp_path / "ws"
    ws.mkdir()
    sha = _make_repo(ws / "node")
    monkeypatch.setenv("MARSHAL_WORKSPACE", str(ws))
    monkeypatch.setenv("MARSHAL_WORKTREE_BASE", str(tmp_path / "wts"))
    # simulate a stale worktree left by a hard-crashed prior run at the deterministic path
    stale = _worktree_path("node", sha)
    os.makedirs(os.path.dirname(stale), exist_ok=True)
    subprocess.run(["git", "-C", str(ws / "node"), "worktree", "add", "--detach", stale, sha],
                   check=True, capture_output=True, text=True)
    assert os.path.isdir(stale)
    # a new deep_worktree on the SAME ref must self-heal and succeed (not fail on 'exists')
    with _deep_worktree("node", sha) as wt:
        assert wt == stale
        assert os.path.exists(os.path.join(wt, "f.txt"))
    assert not os.path.isdir(stale)   # still torn down cleanly at the end


def _fake_bin(tmp_path, name, body):
    p = tmp_path / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)
    return str(p)


def test_invoke_claude_success_returns_stdout(tmp_path, monkeypatch):
    fake = _fake_bin(tmp_path, "claude_ok.sh", 'echo "did review"; exit 0')
    monkeypatch.setenv("MARSHAL_CLAUDE_BIN", fake)
    out = _invoke_claude("prompt", cwd=str(tmp_path), timeout_s=10)
    assert "did review" in out


def test_inline_patch_reaches_cli_stdin_byte_for_byte(tmp_path, monkeypatch):
    fake = _fake_bin(tmp_path, "claude_input.sh", 'test "$1" = "-p" && test "$2" = "instructions" && cat > patch')
    monkeypatch.setenv("MARSHAL_CLAUDE_BIN", fake)
    patch = "diff --git a/a b/a\n+changed 痕迹\r\n".encode()
    _invoke_claude("instructions", cwd=str(tmp_path), timeout_s=10, patch=patch)
    assert (tmp_path / "patch").read_bytes() == patch


def test_invoke_claude_nonzero_exit_raises(tmp_path, monkeypatch):
    fake = _fake_bin(tmp_path, "claude_fail.sh", 'echo "boom" 1>&2; exit 3')
    monkeypatch.setenv("MARSHAL_CLAUDE_BIN", fake)
    with pytest.raises(DeepReviewError, match="exited 3"):
        _invoke_claude("prompt", cwd=str(tmp_path), timeout_s=10)


def test_invoke_claude_timeout_raises(tmp_path, monkeypatch):
    fake = _fake_bin(tmp_path, "claude_hang.sh", 'sleep 5; exit 0')
    monkeypatch.setenv("MARSHAL_CLAUDE_BIN", fake)
    with pytest.raises(subprocess.TimeoutExpired):
        _invoke_claude("prompt", cwd=str(tmp_path), timeout_s=1)


def _deep_env(tmp_path, monkeypatch, verdict_json):
    """A fake claude that writes a verdict file into its cwd (the worktree)."""
    monkeypatch.setattr("marshal_core.github_backfill.fetch_pulls", lambda *_: [])
    monkeypatch.delenv("MARSHAL_DEEP_INLINE_DIFF", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    sha = _make_repo(ws / "node")
    monkeypatch.setenv("MARSHAL_WORKSPACE", str(ws))
    monkeypatch.setenv("MARSHAL_WORKTREE_BASE", str(tmp_path / "wts"))
    fake = _fake_bin(tmp_path, "claude_review.sh",
                     f"cat > {VERDICT_FILE} <<'EOF'\n{verdict_json}\nEOF\nexit 0")
    monkeypatch.setenv("MARSHAL_CLAUDE_BIN", fake)
    return sha


def test_run_deep_writes_gate_run_and_finishes(db_session, tmp_path, monkeypatch):
    sha = _deep_env(tmp_path, monkeypatch,
                    '{"verdict":"needs_human","summary":"looks risky",'
                    '"findings":["f1","f2"],"invariants_run":3,"invariants_pass":3}')
    s = Store(db_session)
    job = s.enqueue_job(change_ref=sha, repo="node", kind="deep")
    s.claim_next_job()
    _run_deep(s, job)
    done = s.get_job(job["id"])
    assert done["status"] == "done"
    assert done["result"]["verdict"] == "needs_human"
    gid = done["result"]["gate_run_id"]
    gr = s.get_gate_run(gid)
    assert gr.verdict == "needs_human"
    assert gr.evidence["source"] == "dashboard-worker"
    assert gr.evidence["job_id"] == job["id"]
    assert gr.evidence["findings"] == ["f1", "f2"]
    assert gr.evidence["review_metrics"]["model_tokens"] is None


def test_run_deep_propagates_on_bad_verdict(db_session, tmp_path, monkeypatch):
    sha = _deep_env(tmp_path, monkeypatch, '{"verdict":"lgtm"}')
    s = Store(db_session)
    job = s.enqueue_job(change_ref=sha, repo="node", kind="deep")
    s.claim_next_job()
    with pytest.raises(DeepReviewError):
        _run_deep(s, job)


def test_run_once_deep_success_end_to_end(db_session, tmp_path, monkeypatch):
    sha = _deep_env(tmp_path, monkeypatch,
                    '{"verdict":"pass","summary":"ok","findings":[],'
                    '"invariants_run":2,"invariants_pass":2}')
    s = Store(db_session)
    job = s.enqueue_job(change_ref=sha, repo="node", kind="deep")
    assert run_once(s, CowboyPack()) is True
    done = s.get_job(job["id"])
    assert done["status"] == "done"
    assert done["result"]["verdict"] == "pass"
    assert done["result"]["gate_run_id"] is not None


def test_run_once_deep_timeout_marks_failed(db_session, tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    sha = _make_repo(ws / "node")
    monkeypatch.setenv("MARSHAL_WORKSPACE", str(ws))
    monkeypatch.setenv("MARSHAL_WORKTREE_BASE", str(tmp_path / "wts"))
    hang = _fake_bin(tmp_path, "claude_hang.sh", "sleep 5; exit 0")
    monkeypatch.setenv("MARSHAL_CLAUDE_BIN", hang)
    monkeypatch.setenv("MARSHAL_DEEP_TIMEOUT_S", "1")
    s = Store(db_session)
    job = s.enqueue_job(change_ref=sha, repo="node", kind="deep")
    assert run_once(s, CowboyPack()) is True
    failed = s.get_job(job["id"])
    assert failed["status"] == "failed"          # never left 'running'
    assert "Timeout" in failed["error"] or "timed out" in failed["error"].lower()


def test_deep_worktree_rejects_repo_path_traversal(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "node")
    monkeypatch.setenv("MARSHAL_WORKSPACE", str(ws))
    monkeypatch.setenv("MARSHAL_WORKTREE_BASE", str(tmp_path / "wts"))
    with pytest.raises(DeepReviewError, match="escapes workspace"):
        with _deep_worktree("../evil", "HEAD"):
            pass


def test_parse_verdict_non_object_json_raises(tmp_path):
    p = tmp_path / VERDICT_FILE
    p.write_text('["not","an","object"]')
    with pytest.raises(DeepReviewError, match="not a JSON object"):
        _parse_verdict(str(p))


def test_invoke_claude_passes_permission_mode_and_allowed_tools(tmp_path, monkeypatch):
    fake = _fake_bin(tmp_path, "claude_args.sh", 'echo "$@"')
    monkeypatch.setenv("MARSHAL_CLAUDE_BIN", fake)
    monkeypatch.setenv("MARSHAL_CLAUDE_PERMISSION_MODE", "acceptEdits")
    monkeypatch.setenv("MARSHAL_CLAUDE_ALLOWED_TOOLS", "Bash Read Write")
    out = _invoke_claude("do the review", cwd=str(tmp_path), timeout_s=10)
    assert "--permission-mode acceptEdits" in out
    assert "--allowedTools Bash Read Write" in out


def test_invoke_claude_omits_perm_flags_when_unset(tmp_path, monkeypatch):
    fake = _fake_bin(tmp_path, "claude_args2.sh", 'echo "$@"')
    monkeypatch.setenv("MARSHAL_CLAUDE_BIN", fake)
    monkeypatch.delenv("MARSHAL_CLAUDE_PERMISSION_MODE", raising=False)
    monkeypatch.delenv("MARSHAL_CLAUDE_ALLOWED_TOOLS", raising=False)
    out = _invoke_claude("x", cwd=str(tmp_path), timeout_s=10)
    assert "--permission-mode" not in out
    assert "--allowedTools" not in out


def test_deep_prompt_is_scoped_and_budgeted(monkeypatch):
    from marshal_core.worker import _deep_prompt
    monkeypatch.setenv("MARSHAL_DEEP_BUDGET_MIN", "40")
    monkeypatch.setenv("MARSHAL_DEEP_MAX_FINDINGS", "8")
    p = _deep_prompt({"kind": "commit", "head": "abc123", "repo": "node"})
    assert "abc123" in p and "node" in p
    assert "DIFF of this commit" in p and "NOT the whole repository" in p   # scoped
    assert "40 minutes" in p and "cap proven findings at 8" in p            # budgeted
    assert "NEVER run unbounded" in p                                        # converge, don't hang
    assert "do NOT post" in p and "MARSHAL_VERDICT.json" in p               # local-only + contract


@pytest.mark.parametrize("inline", [False, True])
def test_deep_job_keeps_original_pr_range_when_refs_advance(db_session, tmp_path, monkeypatch, inline):
    base = _deep_env(tmp_path, monkeypatch, '{"verdict":"pass"}')
    repo = tmp_path / "ws/node"

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    def add_file(name):
        (repo / name).write_text(name)
        git("add", name)
        git("commit", "-qm", name)
        return git("rev-parse", "HEAD")

    git("switch", "-qc", "feature")
    add_file("first")
    head = add_file("second")
    git("switch", "-qc", "target", base)
    base_tip = add_file("base-only")
    monkeypatch.setenv("MARSHAL_GH_ORG", "sample")
    monkeypatch.setenv("MARSHAL_DEEP_POST", "1")
    if inline:
        monkeypatch.setenv("MARSHAL_DEEP_INLINE_DIFF", "1")
    expected_patch = subprocess.check_output(["git", "-C", repo, "diff", base, head, "--"])
    model_totals = {
        "a": {"inputTokens": 19, "cacheReadInputTokens": 9, "cacheCreationInputTokens": 3, "outputTokens": 8},
        "b": {"inputTokens": 25, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 7, "outputTokens": 4},
    }

    def pulls(org, repo_name, sha):
        assert (org, repo_name, sha) == ("sample", "node", head)
        return [{"number": 1257, "head": {"sha": base}},
                {"number": 1200, "head": {"sha": head}, "base": {"sha": base_tip}}]

    monkeypatch.setattr("marshal_core.github_backfill.fetch_pulls", pulls)

    def review(prompt, cwd, timeout_s, *, patch=None):
        git("switch", "-q", "feature")
        add_file("after-dispatch")
        assert "sample/node PR #1200" in prompt and "gh pr diff" not in prompt
        assert "FULL PR diff" in prompt and "MARSHAL_VERDICT.json" in prompt
        assert f"git diff --no-color --no-ext-diff --no-textconv {base} {head} --" in prompt
        assert patch == (expected_patch if inline else None)
        assert ("Stdin supplies" in prompt) == inline
        files = subprocess.check_output(["git", "diff", "--name-only", base, head], cwd=cwd, text=True)
        assert files.splitlines() == ["first", "second"]
        Path(cwd, VERDICT_FILE).write_text('{"verdict":"pass"}')
        return json.dumps({"type": "result", "usage": {"input_tokens": 2},
                           "modelUsage": {k: {**v, "costUSD": 1} for k, v in model_totals.items()}})

    monkeypatch.setattr("marshal_core.worker._invoke_claude", review)
    posts = []
    monkeypatch.setattr("marshal_core.github_backfill.post_pr_comment", lambda *args: posts.append(args))
    store = Store(db_session)
    job = store.enqueue_job(change_ref=head, repo="node", kind="deep")
    store.claim_next_job()
    _run_deep(store, job)
    result = store.get_job(job["id"])["result"]
    evidence = store.get_gate_run(result["gate_run_id"]).evidence
    assert evidence["review_metrics"]["model_tokens"] == model_totals
    assert evidence["review_metrics"]["elapsed_ms"] > 0
    assert evidence["diff_delivery"] == (
        {"method": "stdin", "bytes": len(expected_patch), "sha256": hashlib.sha256(expected_patch).hexdigest()}
        if inline else {"method": "lookup"}
    )
    assert evidence["review_scope"] == {
        "kind": "pull_request", "org": "sample", "repo": "node", "pr": 1200,
        "base": base, "base_tip": base_tip, "head": head,
    }
    assert len(posts) == 1 and posts[0][:3] == ("sample", "node", 1200)
    assert f"{base}..{head}" in posts[0][3]


def test_top_level_and_partial_usage_do_not_become_committee_totals():
    from marshal_core.worker import _model_tokens

    for data in ({"usage": {"input_tokens": 12}}, {"modelUsage": {"a": {"inputTokens": 12}}}):
        assert _model_tokens(json.dumps({"type": "result", **data})) is None


def test_inline_diff_falls_back_without_sending_partial_content(tmp_path, monkeypatch):
    from marshal_core import worker

    repo = tmp_path / "repo"
    base = _make_repo(repo)
    scope = {"kind": "pull_request", "base": base, "head": base}
    assert worker._initial_pr_diff(scope, repo) == (None, "empty")
    assert worker._initial_pr_diff({"kind": "commit"}, repo) == (None, "commit_scope")
    (repo / "f.txt").write_text("changed\n")
    subprocess.run(["git", "-C", repo, "commit", "-qam", "change"], check=True)
    scope["head"] = "HEAD"
    raw = subprocess.check_output(["git", "-C", repo, "diff", base, "HEAD"])
    monkeypatch.setattr(worker, "INLINE_DIFF_LIMIT", len(raw))
    assert worker._initial_pr_diff(scope, repo) == (raw, "stdin")
    monkeypatch.setattr(worker, "INLINE_DIFF_LIMIT", len(raw) - 1)
    assert worker._initial_pr_diff(scope, repo) == (None, "over_limit")
    monkeypatch.setattr(worker, "INLINE_DIFF_LIMIT", 16384)
    (repo / "f.txt").write_bytes(b"changed\xff\n")
    subprocess.run(["git", "-C", repo, "commit", "-qam", "invalid UTF-8"], check=True)
    assert worker._initial_pr_diff(scope, repo) == (None, "non_text")
    scope["head"] = "missing"
    assert worker._initial_pr_diff(scope, repo) == (None, "git_error")


@pytest.mark.parametrize("same_heads", [0, 2])
def test_association_alone_cannot_select_a_pr(tmp_path, monkeypatch, same_heads):
    from marshal_core.worker import _review_scope

    repo = tmp_path / "repo"
    head = _make_repo(repo)
    pulls = [{"number": 1, "head": {"sha": "later-commit"}}]
    pulls += [{"number": n + 2, "head": {"sha": head}} for n in range(same_heads)]
    monkeypatch.setattr("marshal_core.github_backfill.fetch_pulls", lambda *_: pulls)
    scope = _review_scope("node", str(repo))
    assert scope["kind"] == "commit" and scope["head"] == head


def test_pr_base_tip_can_be_fetched_by_sha(tmp_path, monkeypatch):
    from marshal_core.worker import _review_scope

    origin = tmp_path / "origin"
    common = _make_repo(origin)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--no-local", origin, clone], check=True)

    def advance(repo):
        subprocess.run(["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", repo.name], check=True)
        return subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()

    head, base_tip = advance(clone), advance(origin)
    pull = {"number": 29, "head": {"sha": head}, "base": {"sha": base_tip}}
    monkeypatch.setattr("marshal_core.github_backfill.fetch_pulls", lambda *_: [pull])
    assert _review_scope("node", str(clone))["base"] == common
    pull["base"]["sha"] = "f" * 40
    with pytest.raises(subprocess.CalledProcessError):
        _review_scope("node", str(clone))

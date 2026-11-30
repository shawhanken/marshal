import json
import subprocess

from marshal_core.cli import main
from marshal_core.omissions import Edit, _edit_matches


def test_review_omissions_recovers_an_unchanged_peer_from_pinned_history(tmp_path, capsys):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "change")
        return git("rev-parse", "HEAD")

    def append(name, text):
        with (root / name).open("a") as f:
            f.write(text)

    git("init", "-q")
    source, peer = "engine.py", "other [v1].py"
    original = ("def persist(ledger, target):\n    payload = ledger.snapshot_bytes()\n"
                "    target.write_unchecked(payload)\n    return ledger.generation()\n")
    for name in (source, peer):
        (root / name).write_text(original)
    (root / "noise.py").write_text("count = 0\n")
    commit()
    for n in range(4):
        for name in (source, peer):
            append(name, f"rev_{n} = {n}\n")
        commit()
        append("noise.py", f"counter_{n} = {n}\n")
        base = commit()
    (root / source).write_text((root / source).read_text().replace("write_unchecked", "write_durably"))
    head = commit()
    # A later fix plus dirty files must not leak into a replay at the original pair.
    (root / peer).write_text((root / peer).read_text().replace("write_unchecked", "write_durably"))
    resolved = commit()
    (root / source).write_text("dirty\n")

    def review(*extra):
        assert main(["review-omissions", "--repo-root", str(root), "--base", base, "--head", head,
                     "--cache", str(tmp_path / "cache.db"), *extra]) == 0
        return json.loads(capsys.readouterr().out)

    row, = review()["candidates"]
    assert row["path"] == peer and row["source"] == source
    assert row["history"]["together"] == 4 and row["history"]["source_changes"] == 4
    assert {head, resolved}.isdisjoint(row["history"]["examples"])
    assert row["edit"]["before"] == ["target.write_unchecked(payload)"]
    assert row["edit"]["after"] == ["target.write_durably(payload)"]
    assert row["edit"]["peer_head_line"] == 3 and row["edit"]["context_lines"] == 2
    warm = review("--signal", "history")
    assert warm["coverage"]["cached_commits"] == warm["coverage"]["history_commits"]
    assert warm["candidates"][0]["edit"] is None
    assert review("--signal", "edit")["candidates"][0]["history"] is None
    assert not review("--head", resolved)["candidates"]
    assert not review("--scope", "elsewhere")["candidates"]


def test_diff_insertion_seam_repeats_and_already_applied_wrapper():
    old = "commit_batch(records)"
    edit = Edit("x.py", 2, (old,), ("check_invariants()", old), "prepare_records(entries)", "", old)
    assert not list(_edit_matches(["check_invariants()", old], [edit]))
    sites = list(_edit_matches([old, "prepare_records(entries)", old], [edit]))
    assert sites == [(edit, 3, 1)]
    seam = Edit("x.py", 1, ("begin_transaction()", old),
                ("begin_transaction()", "check_invariants()", old), "", "", "begin_transaction()")
    assert list(_edit_matches(list(seam.before), [seam]))[0][1] == 1
    assert not list(_edit_matches(list(seam.after), [seam]))

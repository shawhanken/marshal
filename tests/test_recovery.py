import json
import subprocess
import sys

import pytest

from marshal_core.cli import main
from marshal_core.recovery import Property, _check_side, _entry_hit, RustEntry


CONTRACT = """version = 1
[[property]]
id = "one"
watch = ["store"]
[property.expect]
copies = 1
"""

DRIVER = """import json, os, subprocess, sys
from pathlib import Path
build = Path(os.environ["MARSHAL_BUILD"])
phase = sys.argv[1]
if phase == "prepare":
    src = subprocess.check_output(["git", "-C", os.environ["MARSHAL_REPO_ROOT"],
                                   "show", os.environ["MARSHAL_REVISION"] + ":store/mode"])
    (build/"mode").write_bytes(src)
elif phase == "exercise":
    mode = (build/"mode").read_text()
    state = Path("copies")
    assert not state.exists()
    state.write_text("1")
    for i, label in enumerate(["write", "write"], start=1):
        state.write_text("0" if mode == "split" and i == 1 else "1")
        print(json.dumps(label), flush=True)
        if int(sys.argv[2]) == i:
            os._exit(86)
else:
    print(json.dumps({"copies": int(Path("copies").read_text())}))
"""


def test_cli_uses_base_contract_and_pinned_snapshots(tmp_path, capsys):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "test")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    folder = root / ".marshal"
    folder.mkdir()
    contract = folder / "recovery.toml"
    contract.write_text(CONTRACT)
    (root / "store").mkdir()
    mode = root / "store/mode"
    mode.write_text("split")
    base = commit()
    mode.write_text("combined")
    contract.unlink()
    head = commit()
    mode.write_text("split")
    driver = tmp_path / "probe.py"
    driver.write_text(DRIVER)
    args = ["recovery-check", "--repo-root", str(root), "--base", base, "--head", head,
            "--driver", str(driver)]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["contract_revision"] == base and result["contract_changed"]
    row, = result["properties"]
    assert row["comparison"] == "base_only_violation"
    assert row["base"]["witness"] == {"cut": 1, "steps": ["write"], "failed": ["copies"],
                                      "observed": {"copies": 0}}
    assert row["head"]["tested_cuts"] == 2
    assert main([*args, "--max-cuts", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["properties"][0]["comparison"] == "inconclusive"
    assert main([*args, "--head", base, "--driver", "/unused"]) == 0
    assert json.loads(capsys.readouterr().out)["properties"][0]["comparison"] == "not_triggered"


@pytest.mark.parametrize("corruption,reason", [
    ('if int(sys.argv[2]) == i:', "trace prefix"),
    ('os._exit(86)', "expected 86"),
    ('int(Path("copies").read_text())', "wrongly typed"),
])
def test_incomplete_or_invalid_driver_cannot_pass(tmp_path, corruption, reason):
    changes = {'if int(sys.argv[2]) == i:': 'if int(sys.argv[2]) == i + 1 or int(sys.argv[2]) == 1 and i == 2:',
               'os._exit(86)': 'sys.exit(0)', 'int(Path("copies").read_text())': 'True'}
    driver = tmp_path / "probe.py"
    text = DRIVER.replace(corruption, changes[corruption])
    start, end = text.index("    src ="), text.index('elif phase ==')
    driver.write_text(text[:start] + '    (build/"mode").write_text("combined")\n' + text[end:])
    result = _check_side([sys.executable, str(driver)], tmp_path, "fixture",
                         Property(id="one", watch=["store"], expect={"copies": 1}), 20)
    assert result["status"] == "inconclusive" and reason in result["error"]


def test_graph_trigger_follows_callees_and_callers_without_crossing_siblings():
    names = ["caller", "entry", "helper", "storage", "sibling"]
    nodes = {name: {"path": name + ".rs", "symbol": name, "kind": "function_item", "test": False,
                    "line": 1, "end": 2} for name in names}
    graph = {"nodes": nodes, "by_path": {n + ".rs": [n] for n in names}, "parse_errors": [],
             "edges": [(a, b, "call") for a, b in [("caller", "entry"), ("caller", "sibling"),
                                                    ("entry", "helper"), ("helper", "storage")]]}
    entry = RustEntry(scope=".", path="entry.rs", symbol="entry")
    assert _entry_hit(graph, entry, {"storage.rs": [(2, 2)]})["entry_to_change"] == [
        "entry", "helper", "storage"]
    assert _entry_hit(graph, entry, {"caller.rs": [(1, 1)]})["reason"] == "callers"
    assert _entry_hit(graph, entry, {"sibling.rs": [(1, 1)]}) is None
    entry.symbol = "renamed"
    assert _entry_hit(graph, entry, {"storage.rs": [(2, 2)]})["reason"] == "entry_unresolved"


def test_cli_resolves_cross_file_change_from_declared_entry(tmp_path, monkeypatch, capsys):
    from marshal_core import recovery

    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-qm", "fixture")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    (tmp_path / ".marshal").mkdir()
    (tmp_path / ".marshal/recovery.toml").write_text(
        'version=1\n[[property]]\nid="one"\nexpect={copies=1}\n'
        'rust_entry={scope=".",path="src/lib.rs",symbol="resume"}\n')
    (tmp_path / "Cargo.toml").write_text('[package]\nname="demo"\n')
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text('mod disk;\npub fn resume() { disk::load(); }\n')
    disk = tmp_path / "src/disk.rs"
    disk.write_text("pub fn load() { load_impl(); }\nfn load_impl() {}\nfn unrelated() {}\n")
    base = commit()
    disk.write_text(disk.read_text().replace("fn load_impl() {}", "fn load_impl() { open(); }"))
    head = commit()
    monkeypatch.setattr(recovery, "_check_side", lambda *a: {"status": "satisfied_at_tested_cuts"})
    args = ["recovery-check", "--repo-root", str(tmp_path), "--cache", str(tmp_path.parent/"graph.db"),
            "--driver", "unused", "--base", base, "--head", head]
    assert main(args) == 0
    row, = json.loads(capsys.readouterr().out)["properties"]
    assert row["comparison"] == "both_satisfied"
    assert row["changed_paths"] == ["src/disk.rs"]
    assert [k.rsplit(":", 1)[-1] for k in row["graph_triggers"]["head"]["entry_to_change"]] == [
        "resume", "load", "load_impl"]
    disk.write_text(disk.read_text().replace("fn unrelated() {}", "fn unrelated() { other(); }"))
    unrelated = commit()
    assert main([*args, "--base", head, "--head", unrelated]) == 0
    assert json.loads(capsys.readouterr().out)["properties"][0]["comparison"] == "not_triggered"


def test_normal_retry_failure_leaves_independent_crash_assertions_testable(tmp_path, monkeypatch):
    from marshal_core import recovery

    def trial(command, env, directory, prop, cut, reference):
        return ["commit"], {"batch_whole": cut == 0, "copies": 2}

    monkeypatch.setattr(recovery, "_invoke", lambda *args, **kwargs: b"")
    monkeypatch.setattr(recovery, "_trial", trial)
    prop = Property(id="batch", watch=["store"], expect={"batch_whole": True, "copies": 1})
    result = _check_side([], tmp_path, "fixture", prop, 32)
    assert result["control_mismatches"] == {"copies": 2}
    assert result["tested_assertions"] == ["batch_whole"]
    assert result["tested_cuts"] == 1 and result["status"] == "violated"
    assert result["witness"]["failed"] == ["batch_whole"]
    prop.expect["copies"] = 3
    monkeypatch.setattr(recovery, "_trial", lambda *a: (["commit"], {"batch_whole": True, "copies": 2}))
    result = _check_side([], tmp_path, "fixture", prop, 32)
    assert result["status"] == "inconclusive" and result["tested_cuts"] == 1
    assert "witness" not in result

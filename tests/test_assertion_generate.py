import json
from pathlib import Path
import subprocess

from marshal_core.cli import main


def test_generated_edits_use_base_seed_and_confirm_changed_writer(tmp_path, capsys):
    root = tmp_path / "repo"
    tests = root / "tests"
    tests.mkdir(parents=True)
    module = root / "writer.py"
    before = "class Array(list):\n    def as_string(self):\n        return str(list(self))\n"
    module.write_text(before)
    suite = tests / "test_writer.py"
    suite.write_text(
        "import pytest\nfrom writer import Array\n\nclass TestArray:\n"
        "    @pytest.mark.parametrize('x', [2], ids=['mode::[x]'])\n"
        "    def test_sequence(self, x):\n        a = Array([1, x, 3])\n"
        "        assert a.as_string() == '[1, 2, 3]'\n"
    )

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.email=test@example.org", "-c", "user.name=Test", "commit", "-qm", "revision")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    base = commit()
    definition = "tests/test_writer.py::TestArray::test_sequence"
    node = definition + "[mode::[x]]"
    graph = tmp_path / "test-graph.json"
    graph.write_text(json.dumps({"status": "passed", "version": 1, "revision": base, "tests": "tests",
                                 "package": "writer.py", "functions": [["writer.py", 2]],
                                 "items": {node: [definition, [0]]}}))
    module.write_text(before.replace("        return", "        if len(self) == 2:\n            return '[,]'\n        return"))
    suite.write_text("raise AssertionError('head tests must not be executed by the generator')\n")
    head = commit()
    module.write_text("raise RuntimeError('dirty source')\n")
    args = ["assertion-replay", "--repo-root", str(root), "--tests", "tests", "--package", "writer.py",
            "--base", base, "--head", head, "--generate", "toml"]
    assert main(args) == 1
    assert "execution graph" in capsys.readouterr().out
    assert main([*args, "--test-graph", str(graph), "--details"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["comparisons"] == {"both_pass": 1}
    probes = report["generated_checks"]
    assert probes["generated"] == 4 and probes["session_errors"] == {}
    assert probes["comparisons"] == {"both_pass": 2, "introduced_oracle_failure": 2}
    assert {r["operation"] for r in probes["findings"]} == {"delete", "slice_delete"}
    assert all(r["seed"] == node and r["base"]["status"] == "pass" and r["head"]["hits"]
               and r["head"]["error"]["toml_oracle"] for r in probes["findings"])
    assert all(r["status"] == "pass" for r in probes["controls"][node].values())
    assert not list(Path(root).glob("_marshal_generated*"))


def test_failed_control_or_unsupported_edit_cannot_be_an_introduced_failure():
    from marshal_core.assertion_generate import generated_checks

    seed = "tests/test_ops.py::test_ops"
    raw = b"def test_ops():\n    values = array()\n    assert values.as_string()\n"
    calls = []

    def run(overlay, nodes):
        calls.append(nodes)
        return {side: {"side": side, "errors": []} for side in ("base", "head")}

    def observe(run, node):
        if run["side"] == "head":
            return {"status": "fail", "hits": [["writer.py", 6]], "error": {"toml_oracle": True}}
        return {"status": "pass", "hits": []}

    result = generated_checks({seed: {"line": 1, "end": 3}}, {"tests/test_ops.py": "src"},
                              {"src": raw}, run, observe, details=False)
    assert result["comparisons"] == {"control_unavailable": 4}
    assert not result["findings"] and len(calls) == 1


def test_different_starting_state_cannot_be_attributed_to_an_edit():
    from marshal_core.assertion_generate import generated_checks

    seed = "tests/test_ops.py::test_ops"
    raw = b"def test_ops():\n    values = array()\n    assert values.as_string()\n"

    def run(overlay, nodes):
        return {side: {"side": side, "errors": []} for side in ("base", "head")}

    def observe(run, node):
        obs = {"status": "pass", "hits": [], "starting_state": "old"}
        if run["side"] == "head" and not node.endswith("_control"):
            obs.update(status="fail", hits=[["writer.py", 6]], error={"toml_oracle": True}, starting_state="other")
        return obs

    result = generated_checks({seed: {"line": 1, "end": 3}}, {"tests/test_ops.py": "suite"},
                              {"suite": raw}, run, observe, details=False)
    assert result["comparisons"] == {"different_starting_state": 4} and result["findings"] == []

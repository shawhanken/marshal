import json
import os
from pathlib import Path
import subprocess
import sys

from marshal_core.cli import main


def test_real_pytest_bank_is_reusable_and_checks_original_controls(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "state")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    writer = repo / "tinywriter.py"
    writer.write_text("import json\n\ndef dumps(data, **kwargs):\n    return json.dumps(data, **kwargs)\n")
    # The helper lives outside the target package. The bank carries its source identity.
    test = repo / "test_calls.py"
    test.write_text("""from tinywriter import dumps

class Text(str):
    pass

def test_public():
    assert dumps(Text('old')) == '"old"'
    assert dumps({'original': 1}, separators=(',', ':')) == '{"original":1}'
    assert dumps([True]) == '[true]'

def test_skip():
    import pytest
    dumps({'skipped': True}, indent=4)
    pytest.skip("these calls must not enter the bank")
""")
    origin = commit()
    bank = tmp_path / "bank.json"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(repo), str(Path(__file__).resolve().parents[1] / "src")]),
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "marshal_core.behavior_record",
           "--marshal-package", "tinywriter.py", "--marshal-call-bank", str(bank), "test_calls.py"]
    subprocess.run(cmd, env=env, cwd=repo, check=True, capture_output=True)
    data = json.loads(bank.read_text())
    assert data["status"] == "passed" and data["revision"] == origin
    assert len(data["bindings"]) == 3 and data["counts"]["passing_tests"] == 1
    assert all(r["test"].endswith("test_public") for r in data["bindings"])
    typed, = [r for r in data["bindings"] if r["slot"]]
    assert typed["slot"]["blob"] == git("rev-parse", origin + ":test_calls.py")

    writer.write_text(writer.read_text().replace("return json.dumps(data, **kwargs)",
                      "return json.dumps({} if data == {'original': 1} else data, **kwargs)"))
    broken = commit()
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps({"version": 1, "reader": "json", "cases": [{"id": "a", "input": {"text": "ok"}}]}))

    def replay(b, h, expected=0):
        assert main(["behavior-replay", "--base", b, "--head", h, "--repo-root", str(repo), "--package",
                     "tinywriter.py", "--suite", str(suite), "--call-bank", str(bank)]) == expected
        return json.loads(capsys.readouterr().out)

    out = replay(origin, broken)
    assert out["cases"][0]["comparison"] == "both_pass"
    records = out["recorded_calls"]["bindings"]
    failure, = [r for r in records if r["control_comparison"] == "introduced"]
    assert failure["fresh_control_reproduced"] and not failure["newly_reached"]
    subclass, = [r for r in records if r["slot"]]
    assert subclass["control_comparison"] == "both_pass" and subclass["comparisons"] == {"both_pass": 1}

    # Editing a class leaves its old behavioral recipe unavailable on that side.
    test.write_text(test.read_text()+"\n# different source\n")
    writer.write_text(writer.read_text()+"\n# another change\n")
    later = commit()
    subclass, = [r for r in replay(broken, later)["recorded_calls"]["bindings"] if r["slot"]]
    assert "missing or changed" in subclass["control"]["head"]["error"]
    data["revision"] = later
    bank.write_text(json.dumps(data))
    assert "ancestor" in replay(origin, broken, 1)["error"]
    writer.write_text(git("show", f"{origin}:tinywriter.py") + "\n")
    commit()
    test.write_text(test.read_text() + "\n# uncommitted test changes\n")
    subprocess.run(cmd, env=env, cwd=repo, check=True, capture_output=True)
    unpinned = json.loads(bank.read_text())
    assert unpinned["bindings"] == [] and unpinned["counts"]["tests_without_pinned_source"] == 2
    test.write_text(test.read_text()+"\ndef test_bad():\n    assert False\n")
    commit()
    assert subprocess.run(cmd, env=env, cwd=repo, capture_output=True).returncode == 1
    assert json.loads(bank.read_text())["status"] == "incomplete"
    assert "completed" in replay(origin, broken, 1)["error"]

import json
import os
from pathlib import Path
import subprocess
import sys

from marshal_core.cli import main


def test_passing_base_graph_routes_old_parameter_cases_for_pure_insertions(tmp_path, capsys):
    root = tmp_path / "checkout"
    pkg, tests = root / "writer", root / "tests"
    pkg.mkdir(parents=True)
    tests.mkdir()
    module = pkg / "__init__.py"
    module.write_text("def render(x):\n    return x\n\ndef untouched():\n    return 1\n")
    test = tests / "test_writer.py"
    test.write_text(
        "import pytest\nfrom writer import render, untouched\n\n"
        "@pytest.mark.parametrize('x', ['a','b'], ids=['id::[x]', 'simple'])\n"
        "def test_render(x):\n    assert render(x) == x\n"
        "def test_unrelated():\n    assert untouched()\n"
        "@pytest.mark.xfail\ndef test_xfail():\n    assert render('a') == 5\n"
    )
    graph = tmp_path / "base.json"

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "snapshot")
        return git("rev-parse", "HEAD")

    def capture(ok=True):
        env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
               "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "marshal_core.assertion_record",
                              "--marshal-test-graph", graph, "--marshal-graph-tests", "tests",
                              "--marshal-graph-package", "writer", "tests"], cwd=root, env=env, capture_output=True)
        assert (run.returncode == 0) == ok, run.stdout + run.stderr

    git("init", "-q")
    base = commit()
    capture()
    artifact = json.loads(graph.read_bytes())
    assert artifact["status"] == "passed" and artifact["passing_items"] == 3
    assert len(artifact["items"]) == 3
    module.write_text(module.read_text().replace("    return x", "    if x == 'a':\n        return None\n    return x"))
    test.write_text("raise AssertionError('future tests must not be loaded')\n")
    head = commit()
    args = ["assertion-replay", "--repo-root", str(root), "--package", "writer", "--tests", "tests",
            "--test-graph", str(graph)]
    assert main([*args, "--base", base, "--head", head, "--details"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["selected_definitions"]["head"] == 0 and len(report["sessions"]) == 4
    assert report["test_graph"]["candidate_items"] == 2
    assert report["comparisons"] == {"prior_contract_changed": 1, "both_pass": 1}
    failure, = [row for row in report["cases"] if row["comparison"] == "prior_contract_changed"]
    assert failure["reproduced"] and failure["node"].endswith("[id::[x]]")
    assert main([*args, "--base", head]) == 1
    assert "exact base" in capsys.readouterr().out
    capture(ok=False)
    assert json.loads(graph.read_bytes())["status"] == "incomplete"


def test_selection_spreads_budget_across_different_base_assertions(tmp_path):
    from marshal_core.assertion_graph import select_tests

    path, file = "writer.py", "tests/test_write.py"
    specs = "def test_a(x):\n    pass\n\ndef test_b():\n    pass\n"
    source = b"def write(x):\n    return x\n"
    items = {file + "::test_a[" + x + "]": [file + "::test_a", [0]] for x in "abc"}
    items[file + "::test_b"] = [file + "::test_b", [0]]
    artifact = tmp_path / "graph"
    artifact.write_text(json.dumps(dict(version=1, revision="base", status="passed", package=path, tests="tests",
                                        functions=[[path, 1]], items=items)))
    entries, _ = select_tests(artifact, "base", path, "tests", {k: {path: "code"} for k in ("base", "head")},
                              {file: "suite"}, {"suite": specs.encode(), "code": source},
                              {k: {path: [(2, 2)]} for k in ("base", "head")}, 2)
    assert list(entries) == [file + "::test_a[a]", file + "::test_b"]

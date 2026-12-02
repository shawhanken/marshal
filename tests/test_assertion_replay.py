import json
import subprocess

import pytest

from marshal_core.cli import main


@pytest.fixture
def project(tmp_path, capsys):
    root = tmp_path / "checkout"
    root.mkdir()
    package = root / "src" / "writer"
    tests = package / "tests"
    tests.mkdir(parents=True)
    (tests / "__init__.py").touch()

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Replay", "-c", "user.email=test@example.org", "commit", "-qm", "rev")
        return git("rev-parse", "HEAD")

    def replay(base, *args):
        assert main(["assertion-replay", "--repo-root", str(root), "--base", base, "--package", "src/writer",
                     "--tests", "src/writer/tests", *args]) == 0
        return json.loads(capsys.readouterr().out)

    git("init", "-q")
    return package / "__init__.py", tests, commit, replay


def test_original_steps_nested_fixtures_and_old_expectation_survive_pr_edits(project):
    module, tests, commit, replay = project
    case = tests / "test_render.py"
    asset = tests / "expected.txt"
    module.write_text("def render(parts):\n    return '/'.join(parts)\n")
    asset.write_text("x/y")
    case.write_text(
        "from pathlib import Path\nfrom writer import render\n\n"
        "def test_render():\n    parts = []\n    parts.extend(['x', 'y'])\n"
        "    assert render(parts) == Path(__file__).with_name('expected.txt').read_text()\n"
    )
    base = commit()
    module.write_text(module.read_text().replace("'/'", "'-'"))
    asset.write_text("x-y")
    case.write_text(case.read_text().replace("parts = []", "parts = list()"))
    commit()
    asset.write_text("dirty")
    module.write_text("raise Exception('worktree imported')\n")
    report = replay(base)
    assert report["comparisons"] == {"prior_contract_changed": 1, "head_contract_distinguishes": 1}
    assert len(report["sessions"]) == 8
    old, new = report["examples"]
    assert old["base"]["status"] == new["head"]["status"] == "pass"
    assert old["reproduced"] and new["reproduced"]
    assert old["head"]["error"]["test_line"] == 7
    assert old["head"]["hits"] == [["src/writer/__init__.py", 2]]
    assert "parts.extend" in old["source"] and "assert render" in old["source"]
    assert old["blob"] != new["blob"]


def test_explicit_unchanged_parameterized_test_and_non_call_errors(project):
    module, tests, commit, replay = project
    module.write_text("def render(x):\n    return x\n")
    (tests / "test_render.py").write_text(
        "import pytest\nfrom writer import render\n\n"
        "class TestWriter:\n    @pytest.mark.parametrize('x', ['keep', 'drop'])\n"
        "    def test_value(self, x):\n        assert render(x) == x\n\n"
        "@pytest.fixture\ndef broken():\n    yield\n    assert False\n\n"
        "def test_teardown(broken):\n    assert render('keep') == 'keep'\n\n"
        "@pytest.mark.xfail\ndef test_xfail():\n    assert render('drop') == 'no'\n"
    )
    base = commit()
    module.write_text(module.read_text().replace("return x", "return 'keep'"))
    commit()
    assert replay(base)["selected_definitions"] == {"base": 0, "head": 0}
    path = "src/writer/tests/test_render.py::"
    result = replay(base, "--test", path + "TestWriter::test_value", "--test", path + "test_teardown",
                    "--test", path + "test_xfail", "--details")
    assert result["comparisons"] == {
        "prior_contract_changed": 1, "head_test_regression": 1, "inconclusive": 4, "both_pass": 2,
    }
    assert all(r["reproduced"] for r in result["cases"] if r["node"].endswith("[drop]"))
    assert len([s for s in result["sessions"] if not s["reused"]]) == 4
    assert all(r["head"]["phases"]["teardown"] == "failed" for r in result["cases"] if "teardown" in r["node"])


def test_pinned_consumer_calls_both_provider_revisions(project, tmp_path, capsys):
    module, provider_tests, commit, _ = project
    module.write_text("def render(value):\n    return value.upper()\n")
    (provider_tests / "test_client.py").write_text("raise AssertionError('wrong test tree')\n")
    base = commit()
    module.write_text("def render(value):\n    return value.lower()\n")
    head = commit()
    module.write_text("raise AssertionError('dirty provider')\n")

    consumer = tmp_path / "consumer"
    package = consumer / "lib/client"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("from writer import render\ndef format_name(value):\n    return render(value)\n")
    tests = consumer / "src/writer/tests"  # Same relative path as the provider fixtures.
    tests.mkdir(parents=True)
    examples = consumer / "examples"
    examples.mkdir()
    fixture = examples / "name.txt"
    fixture.write_text("Ab")
    test_file = tests / "test_client.py"
    test_file.write_text("from pathlib import Path\nfrom client import format_name\nfrom writer import render\n"
                         "def test_name():\n    assert format_name(Path('examples/name.txt').read_text()) == 'AB'\n"
                         "def test_provider_only():\n    assert render('Ab') == 'AB'\n")

    def git(*args):
        return subprocess.check_output(["git", "-C", consumer, *args], text=True).strip()

    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Replay", "-c", "user.email=test@example.org", "commit", "-qm", "consumer")
    rev = git("rev-parse", "HEAD")
    case_blob = git("rev-parse", f"{rev}:src/writer/tests/test_client.py")
    test_file.write_text("raise AssertionError('dirty consumer')\n")
    fixture.write_text("dirty")
    args = ["assertion-replay", "--repo-root", str(module.parents[2]), "--base", base, "--head", head,
            "--package", "src/writer", "--consumer-root", str(consumer), "--consumer-rev", rev,
            "--consumer-package", "lib/client", "--consumer-support", "examples", "--tests", "src/writer/tests",
            "--test", "src/writer/tests/test_client.py::test_name"]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["consumer"]["revision"] == rev and report["revisions"] == {"base": base, "head": head}
    assert report["selected_definitions"] == {"consumer": 1}
    example, = report["examples"]
    assert example["blob"] == case_blob and example["reproduced"]
    assert example["comparison"] == "prior_contract_changed"
    assert example["head"]["hits"] == [["src/writer/__init__.py", 2]]
    assert example["base"]["consumer_calls"] == [
        {"consumer_file": "lib/client/__init__.py", "call_line": 3, "provider_file": "src/writer/__init__.py",
         "provider_function": "render", "changed_file": "src/writer/__init__.py", "changed_line": 2},
    ]
    assert [s["code"] for s in report["sessions"]] == ["base", "head"] * 2
    assert main([*args[:-1], "src/writer/tests/test_client.py::test_provider_only"]) == 0
    direct = json.loads(capsys.readouterr().out)
    assert direct["comparisons"] == {"unattributed_difference": 1}

    # A test that exercises only the provider cannot pass as downstream evidence.
    test_file.write_text("import writer\n\ndef test_name():\n    assert writer.render('Ab') == 'AB'\n")
    git("add", ".")
    git("-c", "user.name=Replay", "-c", "user.email=test@example.org", "commit", "-qm", "without client")
    args[args.index(rev)] = git("rev-parse", "HEAD")
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["comparisons"] == {"inconclusive": 1}
    assert all("client" in s["errors"][0] for s in report["sessions"])


def test_collection_failure_is_inconclusive_and_removed_test_remains_selectable(project):
    module, tests, commit, replay = project
    module.write_text("def old_api():\n    return True\n")
    case = tests / "test_removed.py"
    case.write_text("from writer import old_api\n\ndef test_contract():\n    assert old_api()\n")
    base = commit()
    module.write_text("NEW_API = True\n")
    case.unlink()
    commit()
    report = replay(base)
    assert report["selected_definitions"] == {"base": 1, "head": 0}
    assert report["comparisons"] == {"inconclusive": 1}
    assert report["sessions"][1]["errors"]
    assert report["examples"][0]["head"] == {"status": "unavailable"}


def test_retry_ignores_only_process_addresses_in_instance_repr(project):
    module, tests, commit, replay = project
    module.write_text("def render():\n    return True\n")
    case = tests / "test_value.py"
    case.write_text("from writer import render\n\ndef test_value():\n    assert render(), object()\n")
    base = commit()
    module.write_text(module.read_text().replace("True", "False"))
    commit()
    report = replay(base, "--test", "src/writer/tests/test_value.py::test_value")
    old = report["examples"][0]
    assert old["comparison"] == "prior_contract_changed" and old["reproduced"]
    assert "object at <address>" in old["head"]["error"]["message"]


def test_fixture_submodule_uses_test_revisions_pinned_gitlink(project, tmp_path):
    module, tests, commit, replay = project
    upstream = tmp_path / "fixtures"
    upstream.mkdir()
    subprocess.run(["git", "init", "-q", upstream], check=True)
    data = upstream / "expected.txt"
    data.write_text("old")
    subprocess.run(["git", "-C", upstream, "add", "."], check=True)
    subprocess.run(["git", "-C", upstream, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                    "commit", "-qm", "old fixture"], check=True)
    sub = tests / "samples"
    subprocess.run(["git", "-C", tests, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                    str(upstream), "samples"], check=True)
    test = tests / "test_render.py"
    test.write_text("from writer import render\nfrom pathlib import Path\n"
                    "def test_render():\n    assert render() == (Path(__file__).parent/'samples/expected.txt').read_text()\n")
    module.write_text("def render():\n    return 'old'\n")
    base = commit()
    (sub / "expected.txt").write_text("new")
    subprocess.run(["git", "-C", sub, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                    "commit", "-qam", "new fixture"], check=True)
    module.write_text(module.read_text().replace("'old'", "'new'"))
    commit()
    (sub / "expected.txt").write_text("dirty")
    report = replay(base, "--test", "src/writer/tests/test_render.py::test_render",
                    "--fixture-submodule", "src/writer/tests/samples")
    assert report["comparisons"] == {"prior_contract_changed": 1, "head_contract_distinguishes": 1}

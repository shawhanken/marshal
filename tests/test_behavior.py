import json
import subprocess
from pathlib import Path

from marshal_core.cli import main


def test_behavior_replay_compares_exact_revisions_and_traces_changed_calls(tmp_path, capsys):
    root = tmp_path / "target"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "snapshot")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    pkg = root / "src" / "writer"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .encode import dumps\n")
    code = pkg / "encode.py"
    old = "import json\n\ndef dumps(data):\n    return json.dumps(data)\n"
    code.write_text(old)
    base = commit()
    code.write_text(old.replace("    return", "    data['n'] = True\n    return") + "\ndef other():\n    pass\n")
    changed = commit()
    (root / "notes").write_text("other")
    unrelated = commit()
    code.write_text("def broken(:\n")
    invalid = commit()
    code.write_text("raise AssertionError('dirty files must never be imported')\n")
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps({"version": 1, "reader": "json", "cases": [{"id": "types", "input": {"n": 1}}]}))

    def replay(b, h, *extra):
        assert main(["behavior-replay", "--repo-root", str(root), "--package", "src/writer",
                     "--base", b, "--head", h, "--suite", str(suite), *extra]) == 0
        return json.loads(capsys.readouterr().out)

    result = replay(base, changed)
    item, = result["cases"]
    assert item["comparison"] == "introduced"
    assert item["head"]["changed_functions"] == [
        {"file": "src/writer/encode.py", "line": 4, "definition_line": 3, "calls": ["dumps"]}]
    assert result["coverage"]["head"]["unobserved_functions"] == [
        {"file": "src/writer/encode.py", "line": 7, "name": "other"}]
    assert replay(changed, unrelated)["status"] == "not_triggered"
    assert replay(changed, base)["cases"][0]["comparison"] == "fixed"
    broken = replay(changed, invalid)
    assert broken["cases"][0]["comparison"] == "inconclusive"
    assert broken["entrypoint"]["syntax_change"] == "introduced"
    assert broken["entrypoint"]["head"]["file"] == "src/writer/encode.py"

    adapter = tmp_path / "adapter.py"
    adapter.write_text("def bind(api):\n    return api.dumps\n")
    assert replay(base, changed, "--adapter", str(adapter))["cases"] == [item]

    adapter.write_text("def bind(api):\n    return api.missing_writer\n")
    result = replay(base, changed, "--adapter", str(adapter))
    assert result["status"] == "inconclusive"
    assert "syntax_change" not in result["entrypoint"]
    code.write_text(old)
    (root / "src/writer").rename(root / "writer")
    moved = commit()
    assert replay(changed, moved, "--base-package", "src/writer", "--package", "writer")["cases"][0]["comparison"] == "fixed"


def test_behavior_suite_rejects_duplicate_ids(tmp_path, capsys):
    case = {"id": "same", "input": {}}
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps({"version": 1, "reader": "toml", "cases": [case, case]}))
    assert main(["behavior-replay", "--repo-root", str(Path(__file__).resolve().parents[1]),
                 "--base", "HEAD", "--package", "writer", "--suite", str(suite)]) == 1
    assert "unique" in capsys.readouterr().out


def test_learn_bindings_uses_pinned_test_and_compares_the_same_public_call(tmp_path, capsys):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "change")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    writer = root / "api.py"
    source = """import json

def special(data):
    return json.dumps(data)

def dumps(data, *, compact=False):
    return special(data) if compact else json.dumps(data)
"""
    writer.write_text(source)
    base = commit()
    writer.write_text(source.replace("    return json.dumps(data)",
                                     "    return json.dumps({} if 'edge' in data else data)"))
    probe = root / "test_encoding.py"
    probe.write_text('''from api import dumps as write
raise RuntimeError("Marshal should only parse this module")

def test_reader():
    example = {"check": 1}
    text = write(example, compact=True)
    assert text == '{"check": 1}'

def test_unrelated():
    assert write({}, compact=False) != ""
''')
    head = commit()
    probe.write_text("invalid Python (!\n")
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps({"version": 1, "reader": "json", "cases": [{"id": "affected", "input": {"edge": 1}}]}))
    args = ["behavior-replay", "--repo-root", str(root), "--base", base, "--head", head, "--package", "api.py",
            "--suite", str(suite)]
    assert main(args) == 0
    default = json.loads(capsys.readouterr().out)
    assert default["cases"][0]["comparison"] == "both_pass"
    assert main([*args, "--learn-bindings"]) == 0
    result = json.loads(capsys.readouterr().out)
    learned = result.pop("learned_bindings")
    assert result == default
    item, = learned["bindings"]
    assert item["options"] == {"compact": {"literal": True}}
    assert item["control"]["base"]["outcome"] == item["control"]["head"]["outcome"] == "pass"
    assert item["comparisons"] == {"introduced": 1}
    assert item["newly_reached"][0]["calls"] == ["dumps", "special"]
    assert item["failure_examples"][0]["default_comparison"] == "both_pass"
    assert item["fresh_head_replay"] == {"status": "reproduced", "id": "affected"}


def test_binding_extractor_keeps_path_slot_and_skips_ambiguous_calls():
    import ast
    from marshal_core.behavior_bindings import _asserted_calls, _recipe

    code = """import example as api
from pathlib import Path as P
from example import Encoder as E
encoder = E()
d = {"top": [{"path": P("folder")}]}
assert api.dumps(d, encoder=encoder) == 'text'
assert api.dumps(d, encoder=factory()) == 'text'
"""
    fst, snd = _asserted_calls(ast.parse(code).body, {}, "example.dumps")
    assert _recipe(fst, "example") == {"options": {"encoder": {"class": "Encoder"}},
                                        "fixture": {"top": [{"path": "folder"}]},
                                        "slot": {"path": ["top", 0, "path"], "type": "Path"}}
    assert _recipe(snd, "example") is None
    conditional = "import example\nif maybe:\n    assert example.dumps({}, option=True) == 'text'"
    assert list(_asserted_calls(ast.parse(conditional).body, {}, "example.dumps")) == []


def test_typed_binding_checks_fixture_control_and_normalizes_path_values():
    from types import SimpleNamespace
    from marshal_core.behavior_worker import _bound_cases

    recipe = {"options": {}, "fixture": {"root": {"path": "docs"}},
              "slot": {"type": "PureWindowsPath", "path": ["root", "path"]}}
    suite = {"cases": [{"id": "separators", "input": {"paths": ["a/b", "a/b", "lost"]}}]}

    def encode(value):
        path = value["root"]["path"]
        return json.dumps({"root": {"path": "" if str(path) == "lost" else str(path)}})

    args = (json.loads, suite, {}, {})
    result = _bound_cases(recipe, SimpleNamespace(), encode, *args)
    assert result["control"]["outcome"] == "pass"
    assert [(v["value"], v["outcome"]) for v in result["variants"]] == [("a/b", "pass"), ("lost", "fail")]
    lossy = _bound_cases(recipe, SimpleNamespace(), lambda _: "{}", *args)
    assert lossy["control"]["outcome"] == "fail"
    assert not lossy["variants"]

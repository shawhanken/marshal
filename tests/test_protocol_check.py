import json
import subprocess

from marshal_core.cli import main
from marshal_core.rust_index import rust_facts


def test_checkpoint_lifecycle_from_binary_caller(tmp_path, capsys):
    repo = tmp_path / "demo"
    src = repo / "src"
    src.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    def commit(msg):
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", msg)
        return git("rev-parse", "HEAD")

    def check(base, head):
        assert main(["protocol-check", "--repo-root", str(repo), "--cache", str(tmp_path / "cache"),
                     "--base", base, "--head", head]) == 0
        return json.loads(capsys.readouterr().out)["hypotheses"]

    git("init", "-q")
    (repo / "Cargo.toml").write_text('[package]\nname="demo"\n[[bin]]\nname="tool"\npath="src/tool.rs"')
    caller = src / "tool.rs"
    writer = src / "disk.rs"
    caller.write_text("mod disk;\nfn main() {}\n")
    original = commit("empty")
    caller.write_text("mod disk;\nfn main() { disk::publish(a, b); }\n")
    writer.write_text(
        "fn publish(a: &Path, b: &Path) {\n fs::write(a, v);\n fs::write(\n  b, generation\n );\n}\n"
        "fn resume(b: &Path, a: &Path) {\n let v = fs::read(a)?;\n"
        " let g = match fs::read(b)? { bytes => bytes };\n}\n"
    )
    two_writes = commit("add paired files")
    caller.write_text("mod disk;\nfn main() {}\n")
    disconnected = commit("remove caller")
    caller.write_text("mod disk;\nfn main() {\n if ready() { disk::publish(a, b); }\n}\n")
    changed_caller = commit("change trigger")
    writer.write_text(writer.read_text().replace("b, generation", "b, next_generation"))
    changed_arg = commit("change second save")
    writer.write_text("fn publish(a: &Path, b: &Path) { fs::write(a, pair); }\n")
    single = commit("combine generation and data")
    writer.write_text("bad worktree data")

    added, = check(original, two_writes)
    assert added["observed"] == "head_only" and added["base"] is None
    assert added["model"]["mixed_schedules"] == 2
    assert added["model"]["mixed_if_serialized"] == 0
    assert {tuple(w["final"].values()) for w in added["model"]["witnesses"]} == {
        ("older", "newer"), ("newer", "older")}
    inherited, = check(two_writes, changed_caller)
    assert inherited["observed"] == "both"
    assert inherited["head"]["anchors"] == [
        {"kind": "changed_call", "path": "src/tool.rs", "symbol": "main", "line": 3, "diff_line": 3}]
    assert [r["resource"] for r in inherited["head"]["readers"][0]["reads"]] == ["a", "b"]
    reconnected, = check(disconnected, changed_caller)
    assert reconnected["observed"] == "both" and not reconnected["base"]["anchors"]
    amended, = check(changed_caller, changed_arg)
    anchor, = amended["head"]["anchors"]
    assert (anchor["kind"], anchor["line"], anchor["diff_line"]) == ("changed_write", 3, 4)
    removed, = check(changed_arg, single)
    assert removed["observed"] == "base_only" and removed["head"] is None
    assert not check(single, single)
    writer.write_text(
        "fn publish(a: &Path, b: &Path) { fs::write(a, v); fs::write(b, g); }\n"
        "mod other { fn read(a: &Path, b: &Path) { fs::read(a); fs::read(b); } }\n"
        "#[cfg(test)] mod fixture { fn read(a: &Path, b: &Path) { fs::read(a); fs::read(b); } }\n"
    )
    assert not check(single, commit("no production reader in the writer's module"))


def test_protocol_excludes_conditional_shadowed_and_test_effects():
    source = b"""
    fn branches(a: &Path, b: &Path) { if ok { x.save(a); } else { x.save(b); } }
    fn shadow(a: &Path, b: &Path) { let b = a; x.save(a); x.save(b); }
    fn repeat(a: &Path, b: &Path) { x.save(a); x.save(a); }
    fn cfg(a: &Path, b: &Path) { #[cfg(A)] x.save(a); #[cfg(B)] x.save(b); }
    #[cfg(test)] mod fixtures {
        pub fn fake(a: &Path, b: &Path) { x.save(a); x.save(b); }
    }
    """
    assert not any("protocol_io" in item for item in rust_facts(source)["items"])

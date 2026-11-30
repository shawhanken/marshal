import json
import subprocess

from marshal_core.cli import main


def run_git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


def commit(root, title):
    run_git(root, "add", ".")
    run_git(root, "-c", "user.name=Test", "-c", "user.email=test@example.test",
            "commit", "-qm", title)
    return run_git(root, "rev-parse", "HEAD")


def test_impact_reuses_git_objects_and_keeps_both_sides(tmp_path, capsys):
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-q")
    crate = root / "cbfs/erasure"
    src = crate / "src"
    src.mkdir(parents=True)
    (crate / "Cargo.toml").write_text('[package]\nname = "cbfs-erasure"\n')
    lib = src / "lib.rs"
    lib.write_text("pub struct Enc { pub shards: u8 }\n"
                   "pub fn encode() -> Enc { Enc { shards: 1 } }\n"
                   "pub fn obsolete() {}\n")
    client = root / "cbfs/consumer.rs"
    client.write_text("fn wrapper() {\n let e = cbfs_erasure::encode();\n let _ = e.shards;\n}\n"
                      "fn entry() { wrapper(); }\nfn old() { cbfs_erasure::obsolete(); }\n")
    base = commit(root, "baseline")
    lib.write_text(lib.read_text().replace("shards: 1", "shards: 2")
                   .replace("pub fn obsolete() {}\n", ""))
    head = commit(root, "change encoding and remove old entry")
    client.write_text("// dirty worktree must never supply review evidence\n")
    args = ["--repo-root", str(root), "--scope", "cbfs", "--cache", str(tmp_path / "cache.db")]
    assert main(["impact-index", *args, "--head", base]) == 0
    assert json.loads(capsys.readouterr().out)["symbols"] == 6
    query = ["impact", *args, "--repo", "cbfs", "--focus", "erasure", "--limit", "30",
             "--base", base, "--head", head]
    assert main(query) == 0
    cold = json.loads(capsys.readouterr().out)
    assert cold["cache"] == {"snapshot_hits": 1, "parsed_blobs": 1, "reused_blobs": 1}
    assert cold["current_pack"]["invariants"][0]["id"] == "cbfs.erasure_any_k_reconstructs"
    old = cold["base_evidence"]
    new = cold["head_evidence"]
    assert any("obsolete" in k for k in old["changed_symbols"])
    assert not any("obsolete" in k for k in new["locations"])
    paths = [p["edges"] for p in new["paths"]]
    assert any(len(edges) == 2 and "entry" in edges[1][0] for edges in paths)
    edges = [e for group in paths for e in group]
    assert any(e[2:5] == ["field", 3, "shards"] for e in edges)
    assert any("shards: 2" in e[-1] for e in edges)
    assert main(["impact-index", *args, "--head", head, "--rebuild"]) == 0
    assert json.loads(capsys.readouterr().out)["cache"]["parsed_blobs"] == 2
    assert main([*query, "--code-only"]) == 0
    warm = json.loads(capsys.readouterr().out)
    assert warm["head_evidence"] == new and warm["current_pack"] is None
    assert warm["cache"] == {"snapshot_hits": 2, "parsed_blobs": 0, "reused_blobs": 0}


def test_rust_facts_distinguishes_macros_methods_and_field_reads():
    from marshal_core.rust_index import rust_facts

    facts = rust_facts(b'fn f(){ let v = make(); v.len(); let x = v.size; dbg!(x); }')
    f = facts["items"][0]
    assert [u[:2] for u in f["uses"]] == [["call", "make"], ["field", "make"]]
    assert f["unresolved"] == 1 and f["macros"] == 1
    scoped = rust_facts(b'fn f(v: Other){ {let v = make();} let x = v.size; }')
    assert not any(u[0] == "field" for u in scoped["items"][0]["uses"])
    assert rust_facts(b'fn broken( {')["parse_error"]


def test_impact_reports_unmapped_rust_and_unsupported_changes(tmp_path, capsys):
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-q")
    lib = root / "lib.rs"
    lib.write_text("pub const SIZE:u8 = 1;\n")
    base = commit(root, "baseline")
    lib.write_text("pub const SIZE:u8 = 2;\n")
    (root / "read me.md").write_text("change")
    head = commit(root, "edit constant and docs")
    args = ["impact", "--repo", "cbfs", "--repo-root", str(root), "--cache", str(tmp_path / "db"),
            "--base", base, "--head", head]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["unsupported_files"] == ["read me.md"]
    assert report["head_evidence"]["unmapped_lines"] == [["lib.rs", 1, 1]]
    assert main([*args, "--limit", "0"]) != 0


def test_focused_queries_are_scoped_bounded_and_revision_pinned(tmp_path, capsys):
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-q")
    source = root / "wire.rs"
    source.write_text("enum Msg {\n A {\n #[serde(default)]\n id: u8,\n },\n"
                      " B { id: u8 },\n}\n"
                      "fn build() {}\n#[test]\nfn example() { build(); }\n")
    (root / "other.rs").write_text("fn build() {}\n")
    head = commit(root, "wire types")
    source.write_text("// dirty checkout\n")
    args = ["impact-query", "--repo-root", str(root), "--cache", str(tmp_path / "index"),
            "--head", head]

    def query(symbol, relation, *rest):
        assert main([*args, "--symbol", symbol, "--relation", relation, *rest]) == 0
        return json.loads(capsys.readouterr().out)

    member = query("Msg", "member", "--member", "id")
    assert [r["variant"] for r in member["results"]] == ["A", "B"]
    assert member["results"][0]["line"] == 4
    assert "#[serde(default)]" in member["results"][0]["excerpt"]
    assert query("build", "definition", "--limit", "1")["truncated"]
    tests = query("build", "tests", "--path", "wire.rs")
    assert tests["definitions_matched"] == 1
    assert tests["results"][0]["from"].endswith(":example")
    assert not query("build", "field-users")["results"]
    assert main([*args, "--symbol", "Msg", "--relation", "member"]) != 0


def test_navigation_resolves_declared_imports_traits_and_factory_receivers(tmp_path, capsys, monkeypatch):
    import sqlite3
    from marshal_core import impact

    root = tmp_path / "library"
    root.mkdir()
    run_git(root, "init", "-q")
    sources = {
        "Cargo.toml": '[workspace]\nmembers=["engine","common"]\n[workspace.dependencies]\n'
                      'other={package="common",path="common"}\n',
        "common/Cargo.toml": '[package]\nname="common"\n',
        "common/src/lib.rs": 'pub mod values { pub struct Unrelated; }',
        "engine/Cargo.toml": '[package]\nname="engine"\n[dependencies]\nother.workspace=true\n',
        "engine/src/lib.rs": 'mod service;\nmod consumer;\n#[cfg(test)]\n#[path="checks/legacy.rs"]\n/// old suite\nmod suite;',
        "engine/src/service.rs": 'pub trait View {}\npub fn run() {}\npub struct Request;\n'
                                 'impl Request { pub fn new() -> Self { Self }\n'
                                 ' pub fn foreign() -> u8 { 0 }\n pub fn finish(self) {} }',
        "engine/src/consumer/mod.rs": 'use crate::{service::{Request as Req, run as execute}};\n'
                                      'fn work() { execute(); Req::new().finish(); }\n'
                                      'fn ignored() { Req::foreign().finish(); }\n'
                                      'mod inner { use super::super::service::run; fn task() { run(); } }\n'
                                      'fn local() { let execute = || 7; execute(); }',
        "engine/src/checks/legacy.rs": 'use crate::service::*;\nuse other::values::*;\n'
                                       'fn exercise() { Request::new()\n.finish(); }',
        "engine/src/orphan.rs": 'use crate::service::run; fn outside() { run(); }',
    }
    for name, contents in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents + "\n")
    head = commit(root, "scoped names")
    args = ["--repo-root", str(root), "--cache", str(tmp_path / "cache"), "--head", head]
    assert main(["impact-index", *args]) == 0
    capsys.readouterr()

    # A prewarmed focused query must never read the whole snapshot JSON.
    connect = impact.sqlite3.connect

    def selective_connection(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda op, table, column, *_:
                          sqlite3.SQLITE_DENY if (op, table, column) ==
                          (sqlite3.SQLITE_READ, "rust_snapshot", "graph") else sqlite3.SQLITE_OK)
        return db

    monkeypatch.setattr(impact.sqlite3, "connect", selective_connection)

    def query(symbol, relation):
        assert main(["impact-query", *args, "--symbol", symbol, "--relation", relation]) == 0
        return json.loads(capsys.readouterr().out)

    assert query("View", "definition")["results"][0]["line"] == 1
    assert {r["from"].split(":")[-1] for r in query("run", "callers")["results"]} == {"work", "task"}
    expected = {("engine/src/consumer/mod.rs", 2), ("engine/src/checks/legacy.rs", 4)}
    assert {(r["path"], r["line"]) for r in query("Request::finish", "callers")["results"]} == expected
    assert [r["path"] for r in query("finish", "tests")["results"]] == ["engine/src/checks/legacy.rs"]
    assert query("Request", "field-users")["hint"]
    assert not query("Typo", "definition")["results"]
    monkeypatch.undo()
    # A newly introduced conflicting glob is ambiguous only at the newer revision.
    (root / "common/src/lib.rs").write_text("pub mod values { pub struct Request; }\n")
    next_head = commit(root, "ambiguous glob")
    args[-1] = next_head
    assert not query("finish", "tests")["results"]
    args[-1] = head
    assert len(query("finish", "tests")["results"]) == 1


def test_state_flow_connects_binding_suspension_direct_call_and_field_writer(tmp_path, capsys, monkeypatch):
    from marshal_core import rust_flow

    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-q")
    source = root / "state.rs"
    source.write_text("""struct State { owner: u64 }
struct Other { owner: u64 }
fn persist(_value: u64) {}
impl State {
    async fn flush(&self) {
        let snapshot = self.owner;
        if skip() { unused().await; }
        let _future = async { unrelated().await };
        wait().await;
        if expired() { return; }
        persist(snapshot);
    }
}
impl State { fn replace(&mut self, next: u64) { self.owner = next; } }
impl Other { fn replace(&mut self, next: u64) { self.owner = next; } }
""")
    head = commit(root, "persist a snapshot")
    args = ["impact-query", "--repo-root", str(root), "--cache", str(tmp_path / "index"),
            "--relation", "state-flow"]
    def query(rev, symbol, member):
        assert main([*args, "--head", rev, "--symbol", symbol, "--member", member]) == 0
        return json.loads(capsys.readouterr().out)

    first = query(head, "State::flush", "snapshot")
    [site] = first["results"]
    assert site["text"] == "persist(snapshot)" and site["direction"] == "within"
    assert site["callee"].endswith(":persist")
    assert site["bindings"] == [{"name": "snapshot", "kind": "let", "line": 6, "text": "self.owner"}]
    assert [(e["kind"], e["line"]) for e in site["context"]] == [("await", 9), ("exit_guard", 10)]
    assert [w["line"] for w in site["field_writes"]] == [14]
    [reverse] = query(head, "persist", "snapshot")["results"]
    assert reverse == dict(site, direction="caller")
    (root / "other.txt").write_text("unrelated new revision")
    same_blob = commit(root, "change unrelated file")
    source.write_text("// dirty checkout")
    monkeypatch.setattr(rust_flow, "function_sites",
                        lambda *args: (_ for _ in ()).throw(AssertionError("reparsed identical blob")))
    assert query(same_blob, "State::flush", "snapshot")["results"] == [site]


def test_state_flow_scopes_bindings_and_marks_deferred_bodies():
    from marshal_core.rust_flow import function_sites

    rows = function_sites(b"""fn work(snapshot: Item) {
        { let snapshot = other(); sink(snapshot); }
        let f = |snapshot| sink(snapshot);
        spawn(async move { pause().await; sink(snapshot); });
        sink(snapshot);
        sink(make());
        fn nested(snapshot: Other) { sink(snapshot); }
    }""", 1, "work")
    sinks = [r for r in rows if r["target"] == "sink"]
    assert [r["bindings"][0]["kind"] for r in sinks] == [
        "let", "closure", "parameter", "parameter", "argument_call"]
    assert [e["kind"] for e in sinks[2]["context"]] == ["await", "deferred_body"]
    assert not sinks[3]["context"]
    assert sinks[-1]["bindings"][0]["text"] == "make()"


def test_state_flow_separates_same_line_impls_and_earlier_awaits():
    from marshal_core.rust_flow import function_sites

    source = (b"impl A {fn save(&self) {old().await; let x = a(); sink(x);}} "
              b"impl B {fn save(&self) {let x = b(); pause().await; sink(x);}}")
    [a] = [s for s in function_sites(source, 1, "A::save") if s["target"] == "sink"]
    [b] = [s for s in function_sites(source, 1, "B::save") if s["target"] == "sink"]
    assert a["bindings"][0]["text"] == "a()" and not a["context"]
    assert b["bindings"][0]["text"] == "b()" and b["context"][0]["text"] == "pause().await"

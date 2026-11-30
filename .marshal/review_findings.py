"""Crash and retry a real review-verify batch in a disposable SQLite database."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile


def prepare(build):
    raw = subprocess.check_output(["git", "-C", os.environ["MARSHAL_REPO_ROOT"], "archive",
                                   os.environ["MARSHAL_REVISION"], "src/marshal_core", "src/marshal_pack_cowboy"])
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for item in archive:
            if item.isfile():
                relative = Path(item.name).relative_to("src")
                if ".." in relative.parts:
                    raise ValueError("invalid source path")
                dest = build / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.extractfile(item).read())


def run(phase, build):
    sys.path.insert(0, str(build))
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session
    from marshal_core.cli import main

    db = Path.cwd() / "marshal.db"
    os.environ.update(MARSHAL_DB=f"sqlite:///{db}", MARSHAL_HOME=str(Path.cwd()))

    def cli(*args):
        with redirect_stdout(io.StringIO()) as out:
            code = main(list(args))
        if code:
            raise ValueError(out.getvalue())
        return json.loads(out.getvalue())

    def verify(run_id):
        votes = [{"key": key, "severity": "low", "votes": []} for key in ("first", "second")]
        cli("review-verify", "--votes-json", json.dumps(votes), "--run-id", str(run_id))

    if phase == "recover":
        with sqlite3.connect(db) as conn:
            run_id, = conn.execute("SELECT id FROM review_run WHERE change_ref='probe'").fetchone()
            query = "SELECT key FROM review_finding WHERE run_id=? ORDER BY key"
            before = conn.execute(query, (run_id,)).fetchall()
            verify(run_id)
            after = conn.execute(query, (run_id,)).fetchall()
        print(json.dumps({"whole_batch_before_retry": before in ([], [("first",), ("second",)]),
                          "first_copies_after_retry": after.count(("first",)),
                          "second_copies_after_retry": after.count(("second",))}))
        return

    run_id = cli("review-run-open", "--change-ref", "probe", "--repo", "probe",
                 "--mode", "regular", "--host", "codex", "--model", "fixture",
                 "--skill-rev", os.environ["MARSHAL_REVISION"])["run_id"]
    cut, ordinal = int(sys.argv[2]), 0

    def checkpoint(name):
        nonlocal ordinal
        ordinal += 1
        print(json.dumps(name), file=sys.__stdout__, flush=True)
        if ordinal == cut:
            os._exit(86)

    @event.listens_for(Engine, "after_cursor_execute")
    def after_statement(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("INSERT INTO REVIEW_FINDING "):
            checkpoint("finding insert completed")

    event.listen(Session, "after_commit", lambda _: checkpoint("commit completed"))
    checkpoint("before batch")
    verify(run_id)
    checkpoint("batch returned")


if __name__ == "__main__":
    phase = sys.argv[1]
    build = Path(os.environ["MARSHAL_BUILD"])
    if os.environ["MARSHAL_PROPERTY"] != "review-finding-batch-retry":
        raise ValueError("unknown property")
    if phase == "prepare":
        prepare(build)
    elif phase in {"exercise", "recover"}:
        run(phase, build)
    else:
        raise ValueError("unknown phase")

import sqlite3
import subprocess
import sys

import pytest

from backend.execute_actions import (
    authorize_plan, create_execution_journal, record_execution_intent,
    record_execution_outcome, unresolved_execution_records,
)
from backend.preview_service import build_execution_plan
from backend import lock_service


@pytest.fixture
def fixture_db(tmp_path, monkeypatch):
    monkeypatch.setattr(lock_service, "LOCK_DIR", tmp_path)
    music = tmp_path / "music"
    music.mkdir()
    source = music / "source.wav"
    source.write_bytes(b"fixture audio")
    db = tmp_path / "test.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER, original_path TEXT, lifecycle_state TEXT, last_update TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        conn.execute("INSERT INTO files VALUES (1, ?, 'new', '', 1)", (str(source),))
        conn.execute("INSERT INTO actions VALUES (1, 1, 'move', ?, ?, 'pending', NULL, NULL)", (str(source), str(music / "target.wav")))
        create_execution_journal(conn)
    plan = build_execution_plan(db, [music])
    return db, music, source, plan


def test_intent_survives_reopen_and_blocks_authorization(fixture_db):
    db, music, source, plan = fixture_db
    before = source.read_bytes()
    with sqlite3.connect(db) as conn:
        journal_id = record_execution_intent(conn, plan["plan_hash"], plan["plan"]["actions"][0])
    with sqlite3.connect(db) as conn:
        assert unresolved_execution_records(conn)[0][0] == journal_id
        row = conn.execute("SELECT operation, source_precondition FROM execution_journal").fetchone()
        assert row[0] == "move" and 'sha256' in row[1]
    with pytest.raises(RuntimeError, match="UNRESOLVED_EXECUTION_RECORDS"):
        authorize_plan(db, [music], plan["plan_hash"])
    assert source.read_bytes() == before
    assert not (music / "target.wav").exists()


@pytest.mark.parametrize("outcome", ["success", "failure", "unresolved"])
def test_outcomes_preserve_history(fixture_db, outcome):
    db, _, source, plan = fixture_db
    with sqlite3.connect(db) as conn:
        first = record_execution_intent(conn, plan["plan_hash"], plan["plan"]["actions"][0])
        record_execution_outcome(conn, first, outcome, "result")
        second = record_execution_intent(conn, plan["plan_hash"], plan["plan"]["actions"][0])
        assert second != first
        assert conn.execute("SELECT state, details FROM execution_journal WHERE id=?", (first,)).fetchone() == (outcome, "result")
        with pytest.raises(RuntimeError, match="JOURNAL_OUTCOME_NOT_PENDING"):
            record_execution_outcome(conn, first, "success")
    assert source.read_bytes() == b"fixture audio"


def test_failed_journal_write_raises_and_leaves_no_intent(fixture_db):
    db, _, source, plan = fixture_db
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        with pytest.raises(sqlite3.OperationalError):
            record_execution_intent(conn, plan["plan_hash"], plan["plan"]["actions"][0])
        assert unresolved_execution_records(conn) == []
    assert source.read_bytes() == b"fixture audio"


def test_committed_intent_survives_process_termination(fixture_db):
    db, music, source, plan = fixture_db
    script = (
        "import os,sqlite3; "
        "from backend.preview_service import build_execution_plan; "
        "from backend.execute_actions import record_execution_intent; "
        "import sys; db=sys.argv[1]; root=sys.argv[2]; "
        "p=build_execution_plan(db,[root]); c=sqlite3.connect(db); "
        "record_execution_intent(c,p['plan_hash'],p['plan']['actions'][0]); os._exit(17)"
    )
    result = subprocess.run([sys.executable, "-c", script, str(db), str(music)], check=False)
    assert result.returncode == 17
    with sqlite3.connect(db) as conn:
        assert len(unresolved_execution_records(conn)) == 1
    with pytest.raises(RuntimeError, match="UNRESOLVED_EXECUTION_RECORDS"):
        authorize_plan(db, [music], plan["plan_hash"])
    assert source.read_bytes() == b"fixture audio"

import sqlite3

import pytest

from backend.execute_actions import validate_execution_schema


def test_schema_check_is_read_only_and_rejects_missing_infrastructure(tmp_path):
    db = tmp_path / "isolated.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY)")
    before = db.read_bytes()
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True) as conn:
        with pytest.raises(RuntimeError, match="INCOMPATIBLE_EXECUTION_SCHEMA"):
            validate_execution_schema(conn)
    assert db.read_bytes() == before


def test_schema_check_requires_foreign_keys():
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE files (id INTEGER, original_path TEXT, lifecycle_state TEXT, last_update TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE actions (id INTEGER, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        conn.execute("CREATE TABLE execution_journal (id INTEGER, plan_hash TEXT, action_id INTEGER, operation TEXT, state TEXT, source TEXT, destination TEXT, source_precondition TEXT, updated_at TEXT, details TEXT)")
        with pytest.raises(RuntimeError, match="FOREIGN_KEYS_DISABLED"):
            validate_execution_schema(conn)
        conn.execute("PRAGMA foreign_keys=ON")
        validate_execution_schema(conn)

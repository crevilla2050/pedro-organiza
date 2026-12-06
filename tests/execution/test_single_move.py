import sqlite3

import pytest

from backend import execute_actions as engine, lock_service
from backend.preview_service import build_execution_plan


@pytest.fixture
def move_case(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(lock_service, "LOCK_DIR", locks)
    root = tmp_path / "music"
    root.mkdir()
    source = root / "source.wav"
    target = root / "destination.wav"
    source.write_bytes(b"disposable audio contents")
    db = tmp_path / "test.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT)")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        conn.execute("INSERT INTO files VALUES (1, ?, 'new', '')", (str(source),))
        conn.execute("INSERT INTO actions VALUES (1, 1, 'move', ?, ?, 'pending', NULL, NULL)", (str(source), str(target)))
        engine.create_execution_journal(conn)
    approval = build_execution_plan(db, [root])["plan_hash"]
    return db, root, source, target, approval, locks


def test_physical_move_and_reconciliation(move_case):
    db, root, source, target, approval, locks = move_case
    original = source.read_bytes()
    assert source.exists() and not target.exists()
    result = engine.execute_single_move(db, [root], approval)
    assert result["status"] == "applied"
    assert not source.exists() and target.read_bytes() == original
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT original_path, lifecycle_state FROM files").fetchone() == (str(target), "applied")
        assert conn.execute("SELECT status FROM actions").fetchone() == ("applied",)
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("success",)
    assert list(locks.iterdir()) == []


@pytest.mark.parametrize("failure", ["collision", "source", "journal", "reconcile"])
def test_failures_are_safe_and_detectable(move_case, monkeypatch, failure):
    db, root, source, target, approval, locks = move_case
    if failure == "collision":
        target.write_bytes(b"existing")
    elif failure == "source":
        source.write_bytes(b"changed")
    elif failure == "journal":
        def fail(*args):
            raise sqlite3.OperationalError("simulated journal failure")
        monkeypatch.setattr(engine, "record_execution_intent", fail)
    else:
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TRIGGER reject_reconcile BEFORE UPDATE ON files BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    with pytest.raises((RuntimeError, sqlite3.Error, OSError)):
        engine.execute_single_move(db, [root], approval)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT status FROM actions").fetchone() == ("pending",)
        states = conn.execute("SELECT state FROM execution_journal").fetchall()
    if failure == "reconcile":
        assert not source.exists() and target.read_bytes() == b"disposable audio contents"
        assert states == [("intent",)]
    else:
        assert source.exists() and states == []
        assert target.read_bytes() == b"existing" if failure == "collision" else not target.exists()
    assert list(locks.iterdir()) == []


def test_collision_at_rename_boundary_does_not_overwrite(move_case, monkeypatch):
    db, root, source, target, approval, _ = move_case
    rename = engine._rename_noreplace

    def collide(src_fd, src_name, dst_fd, dst_name):
        target.write_bytes(b"concurrent file")
        return rename(src_fd, src_name, dst_fd, dst_name)

    monkeypatch.setattr(engine, "_rename_noreplace", collide)
    with pytest.raises(FileExistsError):
        engine.execute_single_move(db, [root], approval)
    assert target.read_bytes() == b"concurrent file"
    assert source.read_bytes() == b"disposable audio contents"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("failure",)
        assert conn.execute("SELECT status FROM actions").fetchone() == ("pending",)


def test_source_replaced_after_journal_keeps_intent_unresolved(move_case, monkeypatch):
    db, root, source, target, approval, _ = move_case
    record = engine.record_execution_intent

    def replace_after_intent(*args):
        journal_id = record(*args)
        source.rename(root / "original.wav")
        source.write_bytes(b"replacement")
        return journal_id

    monkeypatch.setattr(engine, "record_execution_intent", replace_after_intent)
    with pytest.raises(RuntimeError, match="SOURCE_PRECONDITION_CHANGED"):
        engine.execute_single_move(db, [root], approval)
    assert source.read_bytes() == b"replacement" and not target.exists()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("intent",)


def test_parent_relocated_after_rename_keeps_intent_unresolved(move_case, monkeypatch, tmp_path):
    db, root, _, _, approval, _ = move_case
    rename = engine._rename_noreplace
    relocated = tmp_path / "relocated"

    def rename_then_relocate(*args):
        rename(*args)
        root.rename(relocated)

    monkeypatch.setattr(engine, "_rename_noreplace", rename_then_relocate)
    with pytest.raises((RuntimeError, OSError)):
        engine.execute_single_move(db, [root], approval)
    assert (relocated / "destination.wav").read_bytes() == b"disposable audio contents"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("intent",)
        assert conn.execute("SELECT status FROM actions").fetchone() == ("pending",)


def test_rename_succeeds_then_raises_remains_unresolved(move_case, monkeypatch):
    db, root, source, target, approval, _ = move_case
    rename = engine._rename_noreplace

    def rename_then_raise(*args):
        rename(*args)
        raise OSError("injected uncertain result")

    monkeypatch.setattr(engine, "_rename_noreplace", rename_then_raise)
    with pytest.raises(OSError):
        engine.execute_single_move(db, [root], approval)
    assert not source.exists() and target.exists()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("intent",)

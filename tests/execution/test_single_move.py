import sqlite3
import os
import tempfile
from pathlib import Path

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
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        conn.execute("INSERT INTO files VALUES (1, ?, 'new', '', 1)", (str(source),))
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


def test_simulated_cross_device_move(move_case, monkeypatch):
    db, root, source, target, approval, _ = move_case
    monkeypatch.setattr(engine, "_same_filesystem", lambda *args: False)
    engine.execute_single_move(db, [root], approval)
    assert not source.exists() and target.read_bytes() == b"disposable audio contents"
    with sqlite3.connect(db) as conn:
        state, details = conn.execute("SELECT state, details FROM execution_journal").fetchone()
        assert state == "success" and "temporary_path" in details
        assert conn.execute("SELECT original_path FROM files").fetchone() == (str(target),)


def test_real_cross_filesystem_move(move_case):
    db, root, source, _, _, _ = move_case
    if not Path("/dev/shm").is_dir():
        pytest.skip("no tmpfs available")
    try:
        destination_dir = tempfile.TemporaryDirectory(prefix="pedro-test-", dir="/dev/shm")
    except PermissionError:
        pytest.skip("tmpfs is not writable")
    with destination_dir as directory:
        other = Path(directory)
        if os.stat(root).st_dev == os.stat(other).st_dev:
            pytest.skip("temporary directories are on the same filesystem")
        target = other / "destination.wav"
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE actions SET dst_path=?", (str(target),))
        approval = build_execution_plan(db, [root, other])["plan_hash"]
        engine.execute_single_move(db, [root, other], approval)
        assert not source.exists()
        assert target.read_bytes() == b"disposable audio contents"
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT original_path FROM files").fetchone() == (str(target),)
            assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("success",)


@pytest.mark.parametrize("failure", ["copy", "verification", "publication", "source_changed", "unlink", "after_copy", "after_publish", "reconcile"])
def test_cross_device_failures_preserve_evidence(move_case, monkeypatch, failure):
    db, root, source, target, approval, _ = move_case
    monkeypatch.setattr(engine, "_same_filesystem", lambda *args: False)
    if failure == "copy":
        monkeypatch.setattr(engine.os, "write", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    elif failure == "verification":
        digest = engine._digest_fd
        calls = [0]
        def bad_digest(fd):
            calls[0] += 1
            return "bad" if calls[0] == 3 else digest(fd)
        monkeypatch.setattr(engine, "_digest_fd", bad_digest)
    elif failure in ("publication", "after_copy"):
        def no_publish(*args):
            if failure == "publication":
                target.write_bytes(b"existing")
            raise OSError("publication interrupted")
        monkeypatch.setattr(engine, "_rename_noreplace", no_publish)
    elif failure == "source_changed":
        rename = engine._rename_noreplace
        def modify_source(*args):
            rename(*args)
            source.write_bytes(b"changed source")
        monkeypatch.setattr(engine, "_rename_noreplace", modify_source)
    elif failure in ("unlink", "after_publish"):
        unlink = engine.os.unlink
        def no_unlink(path, *args, **kwargs):
            if path == source.name:
                raise OSError("source removal interrupted")
            return unlink(path, *args, **kwargs)
        monkeypatch.setattr(engine.os, "unlink", no_unlink)
    else:
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TRIGGER reject_reconcile BEFORE UPDATE ON files BEGIN SELECT RAISE(ABORT, 'injected'); END")
    with pytest.raises((RuntimeError, OSError, sqlite3.Error)):
        engine.execute_single_move(db, [root], approval)
    if failure != "reconcile":
        assert source.exists()
    with sqlite3.connect(db) as conn:
        state, details = conn.execute("SELECT state, details FROM execution_journal").fetchone()
        assert state == "intent" and "temporary_path" in details
        assert conn.execute("SELECT status FROM actions").fetchone() == ("pending",)

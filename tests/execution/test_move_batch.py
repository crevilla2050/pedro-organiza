import sqlite3
import json
import os
import tempfile
from pathlib import Path

import pytest

from backend import execute_actions as engine, lock_service
from backend.preview_service import build_execution_plan


@pytest.fixture
def batch(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(lock_service, "LOCK_DIR", locks)
    root = tmp_path / "music"
    root.mkdir()
    db = tmp_path / "test.sqlite"
    sources = [root / f"source-{i}.wav" for i in range(1, 4)]
    targets = [root / "new" / "nested" / f"track-{i}.wav" for i in range(1, 4)]
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        for i, (source, target) in enumerate(zip(sources, targets), 1):
            source.write_bytes(f"audio-{i}".encode())
            conn.execute("INSERT INTO files VALUES (?, ?, 'new', '', 1)", (i, str(source)))
            conn.execute("INSERT INTO actions VALUES (?, ?, 'move', ?, ?, 'pending', NULL, NULL)", (i, i, str(source), str(target)))
        engine.create_execution_journal(conn)
    approval = build_execution_plan(db, [root])["plan_hash"]
    return db, root, sources, targets, approval, locks


@pytest.mark.parametrize("fail_second", [False, True])
def test_three_move_batch(batch, monkeypatch, fail_second):
    db, root, sources, targets, approval, locks = batch
    assert not targets[0].parent.exists()
    rename = engine._rename_noreplace
    calls = []

    def checked_rename(*args):
        assert (locks / "apply.lock").exists()
        with pytest.raises(lock_service.LockError):
            lock_service.acquire_lock("apply")
        calls.append(1)
        if fail_second and len(calls) == 2:
            raise OSError("injected second failure")
        return rename(*args)

    monkeypatch.setattr(engine, "_rename_noreplace", checked_rename)
    summary = engine.execute_move_batch(db, [root], approval)
    assert summary["successful"] == ([1] if fail_second else [1, 2, 3])
    assert summary["unattempted"] == ([3] if fail_second else [])
    assert not sources[0].exists() and targets[0].read_bytes() == b"audio-1"
    with sqlite3.connect(db) as conn:
        states = conn.execute("SELECT status FROM actions ORDER BY id").fetchall()
        journal = conn.execute("SELECT state FROM execution_journal ORDER BY id").fetchall()
        files = conn.execute("SELECT original_path FROM files ORDER BY id").fetchall()
    if fail_second:
        assert summary["failed"][0]["action_id"] == 2
        assert sources[1].exists() and sources[2].exists() and not targets[2].exists()
        assert states == [("applied",), ("pending",), ("pending",)]
        assert journal == [("success",), ("failure",)]
        assert files == [(str(targets[0]),), (str(sources[1]),), (str(sources[2]),)]
    else:
        assert all(not p.exists() for p in sources)
        assert [p.read_bytes() for p in targets] == [b"audio-1", b"audio-2", b"audio-3"]
        assert states == [("applied",)] * 3 and journal == [("success",)] * 3
        assert files == [(str(p),) for p in targets]
    assert list(locks.iterdir()) == []


def test_source_changed_after_first_stops_batch(batch, monkeypatch):
    db, root, sources, targets, approval, _ = batch
    move = engine._execute_locked_move

    def move_then_change(*args, **kwargs):
        result = move(*args, **kwargs)
        if args[3]["id"] == 1:
            sources[1].write_bytes(b"externally changed")
        return result

    monkeypatch.setattr(engine, "_execute_locked_move", move_then_change)
    result = engine.execute_move_batch(db, [root], approval)
    assert result["successful"] == [1]
    assert result["failed"][0]["action_id"] == 2 and result["unattempted"] == [3]
    assert targets[0].exists() and sources[2].exists()
    with sqlite3.connect(db) as conn:
        state, details = conn.execute("SELECT state, details FROM execution_journal WHERE action_id=2").fetchone()
        assert state == "failure" and json.loads(details)["phase"] == "precondition_rejected"


def test_directory_creation_failure_leaves_intent(batch, monkeypatch):
    db, root, sources, targets, approval, _ = batch
    def fail(*args):
        raise OSError("injected mkdir failure")
    monkeypatch.setattr(engine, "_create_authorized_parent", fail)
    result = engine.execute_move_batch(db, [root], approval)
    assert result["unresolved"][0]["action_id"] == 1
    assert result["unattempted"] == [2, 3] and all(p.exists() for p in sources)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("intent",)


def test_created_directories_are_recorded_in_journal(batch):
    db, root, _, targets, approval, _ = batch
    assert engine.execute_move_batch(db, [root], approval)["successful"] == [1, 2, 3]
    with sqlite3.connect(db) as conn:
        details = json.loads(conn.execute("SELECT details FROM execution_journal WHERE action_id=1").fetchone()[0])
        assert details["created_directories"] == [str(root / "new"), str(targets[0].parent)]


def test_interruption_leaves_intent_and_releases_lock(batch, monkeypatch):
    db, root, sources, _, approval, locks = batch
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr(engine, "_execute_locked_move", interrupt)
    with pytest.raises(KeyboardInterrupt):
        engine.execute_move_batch(db, [root], approval)
    assert all(p.exists() for p in sources) and list(locks.iterdir()) == []
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("intent",)


def test_mixed_real_cross_filesystem_batch(batch):
    db, root, sources, targets, _, _ = batch
    if not Path("/dev/shm").is_dir():
        pytest.skip("no tmpfs")
    with tempfile.TemporaryDirectory(prefix="pedro-batch-", dir="/dev/shm") as directory:
        other = Path(directory)
        if os.stat(root).st_dev == os.stat(other).st_dev:
            pytest.skip("same filesystem")
        cross_target = other / "nested" / "cross.wav"
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE actions SET dst_path=? WHERE id=2", (str(cross_target),))
        approval = build_execution_plan(db, [root, other])["plan_hash"]
        result = engine.execute_move_batch(db, [root, other], approval)
        assert result["successful"] == [1, 2, 3]
        assert targets[0].read_bytes() == b"audio-1"
        assert cross_target.read_bytes() == b"audio-2"
        assert targets[2].read_bytes() == b"audio-3"
        assert all(not source.exists() for source in sources)


def test_batch_refuses_symlink_destination_before_mutation(batch, tmp_path):
    db, root, sources, _, _, _ = batch
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET dst_path=? WHERE id=1", (str(root / "link" / "file.wav"),))
    with pytest.raises(RuntimeError, match="INVALID_DESTINATION"):
        build_execution_plan(db, [root])
    assert all(source.exists() for source in sources) and not list(outside.iterdir())


def test_copy_batch_preserves_sources_and_database_paths(batch):
    db, root, sources, targets, _, _ = batch
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET action='copy'")
    approval = build_execution_plan(db, [root])["plan_hash"]
    result = engine.execute_move_batch(db, [root], approval)
    assert result["successful"] == [1, 2, 3]
    assert [p.read_bytes() for p in sources] == [b"audio-1", b"audio-2", b"audio-3"]
    assert [p.read_bytes() for p in targets] == [b"audio-1", b"audio-2", b"audio-3"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT original_path FROM files ORDER BY id").fetchall() == [(str(p),) for p in sources]
        assert conn.execute("SELECT operation, state FROM execution_journal ORDER BY id").fetchall() == [("copy", "success")] * 3


def test_copy_batch_stops_after_copy_failure(batch, monkeypatch):
    db, root, sources, targets, _, _ = batch
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET action='copy'")
    approval = build_execution_plan(db, [root])["plan_hash"]
    copy = engine._copy_across
    calls = []
    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("injected copy failure")
        return copy(*args, **kwargs)
    monkeypatch.setattr(engine, "_copy_across", fail_second)
    result = engine.execute_move_batch(db, [root], approval)
    assert result["successful"] == [1] and result["unresolved"][0]["action_id"] == 2
    assert result["unattempted"] == [3]
    assert all(p.exists() for p in sources)
    assert targets[0].read_bytes() == b"audio-1" and not targets[2].exists()


def test_real_cross_filesystem_copy(batch):
    db, root, sources, _, _, _ = batch
    with tempfile.TemporaryDirectory(prefix="pedro-copy-", dir="/dev/shm") as directory:
        other = Path(directory)
        if os.stat(root).st_dev == os.stat(other).st_dev:
            pytest.skip("same filesystem")
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE actions SET action='copy'")
            conn.execute("UPDATE actions SET dst_path=? WHERE id=2", (str(other / "track-2.wav"),))
        approval = build_execution_plan(db, [root, other])["plan_hash"]
        assert engine.execute_move_batch(db, [root, other], approval)["successful"] == [1, 2, 3]
        assert (other / "track-2.wav").read_bytes() == sources[1].read_bytes() == b"audio-2"


def test_intent_write_failure_stops_without_mutation(batch, monkeypatch):
    db, root, sources, targets, approval, _ = batch
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("injected journal failure")
    monkeypatch.setattr(engine, "record_execution_intent", fail)
    result = engine.execute_move_batch(db, [root], approval)
    assert result["unresolved"][0]["error"].startswith("INTENT_WRITE_FAILED")
    assert result["unattempted"] == [2, 3]
    assert all(source.exists() for source in sources) and not targets[0].parent.exists()

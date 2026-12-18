import sqlite3

import pytest

from backend import lock_service
from backend.execute_actions import authorize_plan, locked_authorized_plan
from backend.preview_service import build_execution_plan


@pytest.fixture
def setup_plan(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(lock_service, "LOCK_DIR", locks)
    music = tmp_path / "music"
    music.mkdir()
    source = music / "source.wav"
    source.write_bytes(b"disposable sound")
    db = tmp_path / "fixture.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER, original_path TEXT, lifecycle_state TEXT, last_update TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        conn.execute("CREATE TABLE execution_journal (id INTEGER, plan_hash TEXT, action_id INTEGER, operation TEXT, state TEXT, source TEXT, destination TEXT, source_precondition TEXT, updated_at TEXT, details TEXT)")
        conn.execute("INSERT INTO files VALUES (1, ?, 'new', '', 1)", (str(source),))
        conn.execute("INSERT INTO actions VALUES (1, 1, 'move', ?, ?, 'pending', NULL, NULL)", (str(source), str(music / "out.wav")))
    return db, music, source, locks


def preview(db, music):
    return build_execution_plan(db, [music])["plan_hash"]


@pytest.mark.parametrize("approval,error", [(None, "APPROVAL_REQUIRED"), ("incorrect", "APPROVAL_HASH_MISMATCH")])
def test_invalid_approval_leaves_files_and_actions_untouched(setup_plan, approval, error):
    db, music, source, locks = setup_plan
    before = db.read_bytes(), source.read_bytes()
    with pytest.raises(RuntimeError, match=error):
        authorize_plan(db, [music], approval)
    assert (db.read_bytes(), source.read_bytes()) == before
    assert list(locks.iterdir()) == []


def test_correct_approval_returns_plan_and_releases_lock(setup_plan):
    db, music, source, locks = setup_plan
    digest = preview(db, music)
    result = authorize_plan(db, [music], digest)
    assert result["plan_hash"] == digest
    assert source.exists() and not (music / "out.wav").exists()
    assert list(locks.iterdir()) == []


@pytest.mark.parametrize("change", ["action", "source", "destination", "symlink", "schema"])
def test_changed_preconditions_are_rejected(setup_plan, tmp_path, change):
    db, music, source, locks = setup_plan
    digest = preview(db, music)
    if change == "action":
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE actions SET status='applied'")
    elif change == "source":
        source.write_bytes(b"modified")
    elif change == "destination":
        (music / "out.wav").write_bytes(b"other")
    elif change == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        # Replace the not-yet-existing destination with a symlink.
        (music / "out.wav").symlink_to(outside / "target.wav")
    else:
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TABLE execution_journal")
    before = db.read_bytes(), source.read_bytes()
    with pytest.raises(RuntimeError):
        authorize_plan(db, [music], digest)
    assert (db.read_bytes(), source.read_bytes()) == before
    assert list(locks.iterdir()) == []


def test_concurrent_attempt_rejected(setup_plan):
    db, music, _, locks = setup_plan
    digest = preview(db, music)
    held = lock_service.acquire_lock("apply")
    try:
        with pytest.raises(lock_service.LockError):
            authorize_plan(db, [music], digest)
        assert held.exists()
    finally:
        lock_service.release_lock(held)
    assert list(locks.iterdir()) == []


def test_revalidates_after_lock_acquisition(setup_plan, monkeypatch):
    db, music, source, locks = setup_plan
    digest = preview(db, music)
    acquire = lock_service.acquire_lock

    def acquire_then_change(name):
        path = acquire(name)
        source.write_bytes(b"changed after preview and lock")
        return path

    monkeypatch.setattr(lock_service, "acquire_lock", acquire_then_change)
    with pytest.raises(RuntimeError, match="APPROVAL_HASH_MISMATCH"):
        authorize_plan(db, [music], digest)
    assert list(locks.iterdir()) == []
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT status FROM actions").fetchone() == ("pending",)


def test_lock_is_retained_during_authorized_scope_and_released_on_failure(setup_plan):
    db, music, _, locks = setup_plan
    digest = preview(db, music)
    with pytest.raises(ValueError):
        with locked_authorized_plan(db, [music], digest):
            assert (locks / "apply.lock").exists()
            with pytest.raises(lock_service.LockError):
                lock_service.acquire_lock("apply")
            raise ValueError("simulated caller failure")
    assert list(locks.iterdir()) == []

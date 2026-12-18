import sqlite3
import json
import os
import subprocess
import sys
import pty

import pytest

from backend import execute_actions as engine, lock_service
from backend.preview_service import build_execution_plan


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(lock_service, "LOCK_DIR", tmp_path)
    source_root = tmp_path / "source"
    archive = tmp_path / "archive"
    quarantine = tmp_path / "quarantine"
    for root in (source_root, archive, quarantine):
        root.mkdir()
    roots = [source_root, archive, quarantine]
    db = tmp_path / "test.sqlite"
    sources = [source_root / f"track-{i}.wav" for i in range(3)]
    actions = [("archive", archive / "one.wav", None), ("delete", quarantine / "two.wav", None), ("delete", None, "permanent")]
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, delete_mode TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        for i, (source, (action, dest, mode)) in enumerate(zip(sources, actions), 1):
            source.write_bytes(f"audio-{i}".encode())
            conn.execute("INSERT INTO files VALUES (?, ?, 'new', '', ?, 1)", (i, str(source), mode))
            conn.execute("INSERT INTO actions VALUES (?, ?, ?, ?, ?, 'pending', NULL, NULL)", (i, i, action, str(source), str(dest) if dest else None))
        engine.create_execution_journal(conn)
    return db, roots, sources, archive, quarantine


def plan(case):
    db, roots, _, archive, quarantine = case
    return build_execution_plan(db, roots, archive_root=archive, quarantine_root=quarantine)


def run(case, approval, delete_approval=None):
    db, roots, _, archive, quarantine = case
    return engine.execute_move_batch(db, roots, approval, archive_root=archive, quarantine_root=quarantine, permanent_approval=delete_approval)


def test_mixed_archive_quarantine_and_permanent_delete(case):
    db, _, sources, archive, quarantine = case
    p = plan(case)
    assert [a.get("delete_mode") for a in p["plan"]["actions"]] == [None, "quarantine", "permanent"]
    result = run(case, p["plan_hash"], p["plan_hash"])
    assert result["successful"] == [1, 2, 3]
    assert (archive / "one.wav").read_bytes() == b"audio-1"
    assert (quarantine / "two.wav").read_bytes() == b"audio-2"
    assert all(not source.exists() for source in sources)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT action, status FROM actions ORDER BY id").fetchall() == [("archive", "applied"), ("delete", "applied"), ("delete", "applied")]
        assert conn.execute("SELECT operation, state FROM execution_journal ORDER BY id").fetchall() == [("archive", "success"), ("quarantine", "success"), ("delete", "success")]


def test_unauthorized_delete_rejects_whole_batch(case):
    db, _, sources, archive, quarantine = case
    p = plan(case)
    with pytest.raises(RuntimeError, match="PERMANENT_DELETE_AUTHORIZATION_REQUIRED"):
        run(case, p["plan_hash"])
    assert all(source.exists() for source in sources)
    assert not list(archive.iterdir()) and not list(quarantine.iterdir())
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM execution_journal").fetchone() == (0,)


def test_explicit_quarantine_action_remains_quarantine(case):
    db, _, _, _, quarantine = case
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET action='quarantine' WHERE id=2")
    p = plan(case)
    assert run(case, p["plan_hash"], p["plan_hash"])["successful"] == [1, 2, 3]
    assert (quarantine / "two.wav").read_bytes() == b"audio-2"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT operation FROM execution_journal WHERE action_id=2").fetchone() == ("quarantine",)


def test_wrong_hash_and_stale_plan_rejected(case):
    _, _, sources, _, _ = case
    p = plan(case)
    with pytest.raises(RuntimeError, match="APPROVAL_HASH_MISMATCH"):
        run(case, "bad", "bad")
    sources[2].write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="APPROVAL_HASH_MISMATCH"):
        run(case, p["plan_hash"], p["plan_hash"])
    assert all(source.exists() for source in sources)


def test_archive_requires_authorized_root_and_no_collision(case):
    db, roots, _, archive, quarantine = case
    with pytest.raises(RuntimeError, match="OPERATION_ROOT_REQUIRED"):
        build_execution_plan(db, roots, quarantine_root=quarantine)
    (archive / "one.wav").write_bytes(b"existing")
    with pytest.raises(RuntimeError, match="DESTINATION_COLLISION"):
        plan(case)


def test_archive_cannot_escape_its_designated_root(case):
    db, roots, sources, archive, quarantine = case
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET dst_path=? WHERE id=1", (str(roots[0] / "misplaced.wav"),))
    with pytest.raises(RuntimeError, match="DESTINATION_OUTSIDE_OPERATION_ROOT"):
        build_execution_plan(db, roots, archive_root=archive, quarantine_root=quarantine)
    assert all(source.exists() for source in sources)


def test_interrupted_delete_leaves_intent(case, monkeypatch):
    db, _, sources, _, _ = case
    p = plan(case)
    unlink = engine.os.unlink
    def stop(path, *args, **kwargs):
        if path == sources[2].name:
            raise OSError("injected unlink failure")
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(engine.os, "unlink", stop)
    result = run(case, p["plan_hash"], p["plan_hash"])
    assert result["successful"] == [1, 2] and result["unresolved"][0]["action_id"] == 3
    assert sources[2].exists()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT state FROM execution_journal WHERE action_id=3").fetchone() == ("intent",)


def test_cli_headless_requires_separate_authorization(case, tmp_path):
    db, roots, sources, archive, quarantine = case
    config = tmp_path / "config" / "pedro"
    config.mkdir(parents=True)
    (config / "active_db.json").write_text(json.dumps({"db_path": str(db)}))
    env = dict(os.environ, XDG_CONFIG_HOME=str(config.parent), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    base = [sys.executable, "-m", "cli.main", "apply"]
    for root in roots:
        base += ["--root", str(root)]
    base += ["--archive-root", str(archive), "--quarantine-root", str(quarantine)]
    preview = subprocess.run(base, env=env, text=True, capture_output=True)
    assert preview.returncode == 0, preview.stderr
    digest = json.loads(preview.stdout)["plan_hash"]
    rejected = subprocess.run(base + ["--approve-hash", digest], env=env, text=True, capture_output=True)
    assert rejected.returncode == 2 and "PERMANENT_DELETE_AUTHORIZATION_REQUIRED" in rejected.stderr
    assert all(source.exists() for source in sources)
    accepted = subprocess.run(base + ["--approve-hash", digest, "--delete-authorization", digest], env=env, text=True, capture_output=True)
    assert accepted.returncode == 0, accepted.stderr
    assert json.loads(accepted.stdout)["counts"]["successful"] == 3
    assert all(not source.exists() for source in sources)


def test_delete_reconciliation_failure_is_unresolved(case):
    db, _, sources, _, _ = case
    p = plan(case)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TRIGGER fail_delete BEFORE UPDATE ON files WHEN OLD.id=3 BEGIN SELECT RAISE(ABORT, 'injected'); END")
    result = run(case, p["plan_hash"], p["plan_hash"])
    assert result["successful"] == [1, 2] and result["unresolved"][0]["action_id"] == 3
    assert not sources[2].exists()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT state FROM execution_journal WHERE action_id=3").fetchone() == ("intent",)


def test_delete_journal_failure_never_unlinks(case, monkeypatch):
    db, _, sources, _, _ = case
    p = plan(case)
    original = engine.record_execution_intent
    def fail_delete(conn, digest, item, details=None):
        if item["id"] == 3:
            raise sqlite3.OperationalError("injected journal failure")
        return original(conn, digest, item, details)
    monkeypatch.setattr(engine, "record_execution_intent", fail_delete)
    result = run(case, p["plan_hash"], p["plan_hash"])
    assert result["successful"] == [1, 2] and result["unresolved"][0]["action_id"] == 3
    assert sources[2].exists()


def test_interactive_delete_requires_typed_confirmation(case, tmp_path):
    db, roots, sources, archive, quarantine = case
    config = tmp_path / "interactive" / "pedro"
    config.mkdir(parents=True)
    (config / "active_db.json").write_text(json.dumps({"db_path": str(db)}))
    env = dict(os.environ, XDG_CONFIG_HOME=str(config.parent), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    digest = plan(case)["plan_hash"]
    command = [sys.executable, "-m", "cli.main", "apply"]
    for root in roots:
        command += ["--root", str(root)]
    command += ["--archive-root", str(archive), "--quarantine-root", str(quarantine), "--approve-hash", digest, "--delete-authorization", digest]
    master, slave = pty.openpty()
    try:
        process = subprocess.Popen(command, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
        os.close(slave)
        slave = None
        os.write(master, b"NO\n")
        _, error = process.communicate(timeout=20)
        assert process.returncode == 2 and "PERMANENT_DELETE_CONFIRMATION_REQUIRED" in error
        assert all(source.exists() for source in sources)
    finally:
        os.close(master)
        if slave is not None:
            os.close(slave)

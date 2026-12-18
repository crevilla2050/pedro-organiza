import json
import os
import sqlite3
import subprocess
import sys

import pytest

from backend.execute_actions import create_execution_journal


@pytest.fixture
def cli_case(tmp_path):
    config = tmp_path / "config"
    root = tmp_path / "music"
    root.mkdir()
    db = tmp_path / "db.sqlite"
    sources = [root / f"source-{i}.wav" for i in range(2)]
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        for i, source in enumerate(sources, 1):
            source.write_bytes(f"audio-{i}".encode())
            target = root / "output" / f"track-{i}.wav"
            conn.execute("INSERT INTO files VALUES (?, ?, 'new', '', 1)", (i, str(source)))
            conn.execute("INSERT INTO actions VALUES (?, ?, 'move', ?, ?, 'pending', NULL, NULL)", (i, i, str(source), str(target)))
        create_execution_journal(conn)
    active = config / "pedro"
    active.mkdir(parents=True)
    (active / "active_db.json").write_text(json.dumps({"db_path": str(db)}))
    env = dict(os.environ, XDG_CONFIG_HOME=str(config), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    def run(*args):
        return subprocess.run([sys.executable, "-m", "cli.main", "apply", "--root", str(root), *args], env=env, text=True, capture_output=True)
    return db, root, sources, run


def test_preview_approval_and_execution(cli_case):
    db, root, sources, run = cli_case
    before = db.read_bytes()
    preview = run()
    assert preview.returncode == 0, preview.stderr
    result = json.loads(preview.stdout)
    assert result["mode"] == "preview" and result["move_count"] == 2
    assert db.read_bytes() == before and all(s.exists() for s in sources)
    assert run("--approve-hash", "").returncode != 0
    bad = run("--approve-hash", "bad")
    assert bad.returncode != 0 and all(s.exists() for s in sources)
    good = run("--approve-hash", result["plan_hash"])
    assert good.returncode == 0, good.stderr
    assert json.loads(good.stdout)["counts"] == {"successful": 2, "failed": 0, "unresolved": 0, "unattempted": 0}
    assert all(not s.exists() for s in sources)
    assert (root / "output" / "track-1.wav").read_bytes() == b"audio-1"


def test_stale_unsupported_and_unresolved_are_rejected(cli_case):
    db, root, sources, run = cli_case
    digest = json.loads(run().stdout)["plan_hash"]
    sources[0].write_bytes(b"changed")
    stale = run("--approve-hash", digest)
    assert stale.returncode != 0 and all(s.exists() for s in sources)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET action='archive' WHERE id=1")
    unsupported = run()
    assert unsupported.returncode != 0 and "OPERATION_ROOT_REQUIRED" in unsupported.stderr
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET action='move' WHERE id=1")
        conn.execute("INSERT INTO execution_journal (plan_hash, action_id, operation, state, source, source_precondition, updated_at) VALUES ('x', 1, 'move', 'intent', 'x', '{}', 'x')")
    blocked = run()
    assert blocked.returncode != 0 and "UNRESOLVED_EXECUTION_RECORDS" in blocked.stderr
    assert all(s.exists() for s in sources)


def test_partial_batch_failure_reports_counts(cli_case):
    db, root, sources, run = cli_case
    first = root / "output" / "file"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET dst_path=? WHERE id=1", (str(first),))
        conn.execute("UPDATE actions SET dst_path=? WHERE id=2", (str(first / "child.wav"),))
    preview = run()
    assert preview.returncode == 0, preview.stderr
    result = run("--approve-hash", json.loads(preview.stdout)["plan_hash"])
    assert result.returncode == 1, result.stderr
    counts = json.loads(result.stdout)["counts"]
    assert counts["successful"] == 1 and counts["unresolved"] == 1
    assert not sources[0].exists() and sources[1].exists()

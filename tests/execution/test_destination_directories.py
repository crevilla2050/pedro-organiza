import os
import sqlite3

import pytest

from backend.execute_actions import create_execution_journal, record_execution_intent, _create_authorized_parent


def test_nested_directory_creation_requires_committed_intent(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    db = tmp_path / "test.sqlite"
    destination = root / "album" / "disc" / "song.wav"
    item = {"id": 1, "action": "move", "src_path": str(root / "source.wav"), "dst_path": str(destination), "source_precondition": {"sha256": "fixture"}}
    with sqlite3.connect(db) as conn:
        create_execution_journal(conn)
        with pytest.raises(RuntimeError, match="JOURNAL_INTENT_REQUIRED"):
            _create_authorized_parent(destination, [root], conn, 1)
        assert not (root / "album").exists()
        journal_id = record_execution_intent(conn, "fixture-plan", item)
        fd, name = _create_authorized_parent(destination, [root], conn, journal_id)
        os.close(fd)
        assert name == "song.wav" and destination.parent.is_dir()
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("intent",)


def test_existing_symlink_is_not_followed(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    destination = root / "link" / "new" / "song.wav"
    with sqlite3.connect(tmp_path / "test.sqlite") as conn:
        create_execution_journal(conn)
        item = {"id": 1, "action": "move", "src_path": str(root / "source"), "dst_path": str(destination), "source_precondition": {"sha256": "fixture"}}
        journal_id = record_execution_intent(conn, "fixture-plan", item)
        with pytest.raises(OSError):
            _create_authorized_parent(destination, [root], conn, journal_id)
        assert list(outside.iterdir()) == []
        assert conn.execute("SELECT state FROM execution_journal").fetchone() == ("intent",)

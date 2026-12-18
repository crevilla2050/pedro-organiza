import json
import os
import sqlite3
import subprocess
import sys
import pytest

from backend import execute_actions as engine, lock_service
from backend.execute_actions import create_execution_journal
from backend.export_preview import build_export_execution_plan


def test_approved_cli_export_preserves_originals_and_unrelated_actions(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    destination = tmp_path / "export"
    db = tmp_path / "test.sqlite"
    files = []
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, artist TEXT, album TEXT, title TEXT, track TEXT, bitrate INTEGER, size_bytes INTEGER, sha256 TEXT, mark_delete INTEGER, quarantined_path TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT, created_at TEXT NOT NULL)")
        for i, (artist, album) in enumerate((("A", "One"), ("A", "One"), ("B", "Two")), 1):
            source = music / f"{i}.wav"
            source.write_bytes(f"audio-{i}".encode())
            files.append(source)
            conn.execute("INSERT INTO files VALUES (?, ?, 'new', '', ?, ?, ?, ?, 0, 7, NULL, 0, NULL, 1)", (i, str(source), artist, album, f"Song {i}", str(i)))
        conn.execute("INSERT INTO actions VALUES (100, 1, 'move', ?, ?, 'pending', NULL, NULL, 'x')", (str(files[0]), str(music / "unrelated.wav")))
        create_execution_journal(conn)
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps({"name": "collection", "target_root": str(destination), "layout": {"pattern": "{artist}/{album}/{track} - {title}.wav"}}))
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    base = [sys.executable, "-m", "cli.main", "export"]
    def invoke(command, *extra):
        return subprocess.run(base + [command, str(preset), "--db", str(db), "--root", str(tmp_path), *extra], env=env, capture_output=True, text=True)
    preview = invoke("preview")
    assert preview.returncode == 0, preview.stderr
    digest = json.loads(preview.stdout)["plan_hash"]
    assert not destination.exists()
    bad = invoke("apply", "--approve-hash", "incorrect")
    assert bad.returncode != 0 and not destination.exists()
    files[2].write_bytes(b"changed")
    stale = invoke("apply", "--approve-hash", digest)
    assert stale.returncode != 0 and not destination.exists()
    files[2].write_bytes(b"audio-3")
    digest = json.loads(invoke("preview").stdout)["plan_hash"]
    applied = invoke("apply", "--approve-hash", digest)
    assert applied.returncode == 0, applied.stderr + applied.stdout
    assert json.loads(applied.stdout)["counts"]["successful"] == 3
    paths = [destination / "A" / "One" / "01 - Song 1.wav", destination / "A" / "One" / "02 - Song 2.wav", destination / "B" / "Two" / "03 - Song 3.wav"]
    assert [path.read_bytes() for path in paths] == [f"audio-{i}".encode() for i in range(1, 4)]
    assert [path.read_bytes() for path in files] == [f"audio-{i}".encode() for i in range(1, 4)]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT original_path FROM files ORDER BY id").fetchall() == [(str(path),) for path in files]
        assert conn.execute("SELECT action, status FROM actions WHERE id=100").fetchone() == ("move", "pending")
        assert conn.execute("SELECT operation, state FROM execution_journal ORDER BY id").fetchall() == [("copy", "success")] * 3
    collision = invoke("preview")
    assert collision.returncode != 0 and "DESTINATION_COLLISION" in collision.stderr


@pytest.mark.parametrize("failure", ["copy", "journal"])
def test_partial_export_stops_and_keeps_sources(tmp_path, monkeypatch, failure):
    music = tmp_path / "music"
    music.mkdir()
    target = tmp_path / "export"
    db = tmp_path / "test.sqlite"
    monkeypatch.setattr(lock_service, "LOCK_DIR", tmp_path)
    originals = []
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, artist TEXT, album TEXT, title TEXT, track TEXT, bitrate INTEGER, size_bytes INTEGER, sha256 TEXT, mark_delete INTEGER, quarantined_path TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        for i in range(1, 4):
            source = music / f"{i}.wav"
            source.write_bytes(f"audio-{i}".encode())
            originals.append(source)
            conn.execute("INSERT INTO files VALUES (?, ?, 'new', '', 'A', 'Album', ?, ?, 0, 7, NULL, 0, NULL, 1)", (i, str(source), f"Song {i}", str(i)))
        create_execution_journal(conn)
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps({"target_root": str(target), "layout": {"pattern": "{artist}/{album}/{track} - {title}.wav"}}))
    approval = build_export_execution_plan(db, preset, [tmp_path])["plan_hash"]
    copy = engine._copy_across
    calls = []
    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("injected export failure")
        return copy(*args, **kwargs)
    if failure == "copy":
        monkeypatch.setattr(engine, "_copy_across", fail_second)
    else:
        def fail_journal(*args, **kwargs):
            raise sqlite3.OperationalError("injected journal failure")
        monkeypatch.setattr(engine, "record_execution_intent", fail_journal)
    result = engine.execute_move_batch(db, [tmp_path], approval, export_preset=preset)
    if failure == "copy":
        assert len(result["successful"]) == len(result["unresolved"]) == len(result["unattempted"]) == 1
    else:
        assert not result["successful"] and len(result["unresolved"]) == 1 and len(result["unattempted"]) == 2
        assert not target.exists()
    assert all(source.exists() for source in originals)
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT operation, state FROM execution_journal ORDER BY id").fetchall()
        assert rows == ([("copy", "success"), ("copy", "intent")] if failure == "copy" else [])
        assert conn.execute("SELECT original_path FROM files ORDER BY id").fetchall() == [(str(p),) for p in originals]
        if failure == "journal":
            assert conn.execute("SELECT COUNT(*) FROM actions").fetchone() == (0,)


def test_unsupported_preset_options_fail_closed(tmp_path):
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps({"target_root": str(tmp_path / "out"), "layout": {"pattern": "{title}"}, "options": {"copy_album_art": True}}))
    with pytest.raises(RuntimeError, match="UNSUPPORTED_EXPORT_OPTION"):
        build_export_execution_plan(tmp_path / "unused.sqlite", preset, [tmp_path])


def test_killed_export_retains_intent_and_is_not_generic_pending(tmp_path):
    from backend.preview_service import build_execution_plan
    music = tmp_path / "music"
    music.mkdir()
    source = music / "source.wav"
    source.write_bytes(b"disposable source")
    db = tmp_path / "test.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, artist TEXT, album TEXT, title TEXT, track TEXT, bitrate INTEGER, size_bytes INTEGER, sha256 TEXT, mark_delete INTEGER, quarantined_path TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        conn.execute("INSERT INTO files VALUES (1, ?, 'new', '', 'Artist', 'Album', 'Song', '1', 0, 17, NULL, 0, NULL, 1)", (str(source),))
        create_execution_journal(conn)
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps({"target_root": str(tmp_path / "export"), "layout": {"pattern": "{artist}/{album}/{title}.wav"}}))
    approval = build_export_execution_plan(db, preset, [tmp_path])["plan_hash"]
    script = (
        "import os,signal,sys; from backend import execute_actions as e; "
        "e._rename_noreplace=lambda *args: os.kill(os.getpid(),signal.SIGKILL); "
        "e.execute_move_batch(sys.argv[1],[sys.argv[2]],sys.argv[4],export_preset=sys.argv[3])"
    )
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-c", script, str(db), str(tmp_path), str(preset), approval], env=env, capture_output=True)
    assert result.returncode == -9
    with sqlite3.connect(db) as conn:
        action = conn.execute("SELECT status FROM actions").fetchone()
        state, details = conn.execute("SELECT state, details FROM execution_journal").fetchone()
    assert action == ("export_pending",) and state == "intent"
    temporary = json.loads(details)["temporary_path"]
    assert os.path.exists(temporary) and source.read_bytes() == b"disposable source"
    assert build_execution_plan(db, [tmp_path])["plan"]["actions"] == []

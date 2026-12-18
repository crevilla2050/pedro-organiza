import json
import os
import sqlite3
import subprocess
import sys

import pytest

from backend.export_preview import build_preview


def test_existing_export_preview_cli_is_read_only(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    target = tmp_path / "export"
    db = tmp_path / "db.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER, original_path TEXT, artist TEXT, album TEXT, title TEXT, track TEXT, bitrate INTEGER, size_bytes INTEGER, sha256 TEXT, mark_delete INTEGER, quarantined_path TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        for i, (artist, album) in enumerate((("A", "First"), ("B", "Second")), 1):
            source = root / f"{i}.wav"
            source.write_bytes(f"audio-{i}".encode())
            conn.execute("INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, 0, 7, NULL, 0, NULL, 1)", (i, str(source), artist, album, f"Track {i}", str(i)))
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps({"name": "fixture", "target_root": str(target), "layout": {"pattern": "{artist}/{album}/{track} - {title}.wav"}}))
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-m", "cli.main", "export", "preview", str(preset), "--db", str(db), "--json"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    preview = json.loads(result.stdout)
    assert {item["destination"] for item in preview["items"]} == {str(target / "A" / "First" / "01 - Track 1.wav"), str(target / "B" / "Second" / "02 - Track 2.wav")}
    assert not target.exists()


@pytest.mark.parametrize("pattern", ["../escape/{title}", "/outside/{title}"])
def test_export_preview_rejects_escaping_layout(tmp_path, pattern):
    db = tmp_path / "db.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER, original_path TEXT, artist TEXT, album TEXT, title TEXT, track TEXT, bitrate INTEGER, size_bytes INTEGER, sha256 TEXT, mark_delete INTEGER, quarantined_path TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("INSERT INTO files VALUES (1, '/unused', 'a', 'b', 'c', '1', 0, 1, NULL, 0, NULL, 1)")
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps({"target_root": str(tmp_path / "export"), "layout": {"pattern": pattern}}))
    with pytest.raises(ValueError, match="INVALID_EXPORT_LAYOUT"):
        build_preview(str(db), str(preset))


def test_absolute_recommendation_cannot_override_export_root(tmp_path):
    db = tmp_path / "db.sqlite"
    library = tmp_path / "library"
    library.mkdir()
    target = tmp_path / "export"
    target.mkdir()
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER, original_path TEXT, recommended_path TEXT, sha256 TEXT, size_bytes INTEGER, lifecycle_state TEXT, mark_delete INTEGER, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("INSERT INTO files VALUES (1, ?, ?, NULL, 10, 'new', 0, 1)", (str(library / "source.wav"), str(library / "Artist" / "song.wav")))
    code = (
        "from types import SimpleNamespace; from backend.export_plan_builder import build_export_plan; "
        "import sys; p=SimpleNamespace(preset_id='x',target_root=sys.argv[3]); "
        "plan=build_export_plan(p,source_root=sys.argv[2],library_root=sys.argv[2],database_path=sys.argv[1]); "
        "print(plan.actions[0].dst_path)"
    )
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-c", code, str(db), str(library), str(target)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(target / "Artist" / "song.wav")

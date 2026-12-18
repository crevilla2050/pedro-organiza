"""Opt-in real-browser test: PEDRO_RUN_BROWSER_TEST=1 pytest tests/browser."""
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

import pytest

from backend.db_schema import initialize_schema


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_url(url, process):
    for _ in range(100):
        if process.poll() is not None:
            raise AssertionError("test server exited")
        try:
            with urllib.request.urlopen(url, timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError("test server did not start")


@pytest.mark.skipif(os.environ.get("PEDRO_RUN_BROWSER_TEST") != "1", reason="opt-in browser and loopback integration test")
def test_web_export_mark_quarantine_and_delete(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    if not shutil.which("google-chrome") or not shutil.which("node") or not (repo / "music-ui/node_modules/.bin/vite").exists() or not Path("/usr/share/nodejs/ws").exists():
        pytest.fail("browser regression requires Chrome, Node, ws, and the project's installed Vite dependencies")
    music = tmp_path / "music"
    music.mkdir()
    quarantine = tmp_path / "quarantine"
    quarantine.mkdir()
    db = tmp_path / "test.sqlite"
    with sqlite3.connect(db) as conn:
        initialize_schema(conn)

        for i in range(1, 4):
            source = music / f"{i}.wav"
            source.write_bytes(f"audio-{i}".encode())

            conn.execute(
                """
                INSERT INTO files (
                    id,
                    original_path,
                    lifecycle_state,
                    last_update,
                    artist,
                    album_artist,
                    album,
                    title,
                    track,
                    bitrate,
                    size_bytes,
                    mark_delete,
                    bool_exists
                )
                VALUES (
                    ?, ?, 'new', '',
                    'Artist A', 'Artist A', 'Album',
                    ?, ?, 0, ?, 0, 1
                )
                """,
                (
                    i,
                    str(source),
                    f"Song {i}",
                    str(i),
                    source.stat().st_size,
                ),
            )

        conn.commit()
    config = tmp_path / "config" / "pedro"
    config.mkdir(parents=True)
    (config / "active_db.json").write_text(json.dumps({"db_path": str(db)}))
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps({"target_root": str(tmp_path / "export"), "layout": {"pattern": "{artist}/{album}/{track} - {title}.wav"}}))
    api_port, ui_port, debug_port = free_port(), free_port(), free_port()
    env = dict(os.environ, XDG_CONFIG_HOME=str(config.parent), PYTHONDONTWRITEBYTECODE="1", VITE_API_BASE=f"http://127.0.0.1:{api_port}")
    env.pop("PYTHONPATH", None)
    api = subprocess.Popen([sys.executable, "-m", "uvicorn", "api:app", "--host", "127.0.0.1", "--port", str(api_port)], cwd=repo, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ui = subprocess.Popen([str(repo / "music-ui/node_modules/.bin/vite"), "--host", "127.0.0.1", "--port", str(ui_port), "--strictPort"], cwd=repo / "music-ui", env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_url(f"http://127.0.0.1:{api_port}/startup/landing-status", api)
        wait_url(f"http://127.0.0.1:{ui_port}/", ui)
        result = subprocess.run(["node", str(repo / "tests/browser/web_regression.cjs"), str(tmp_path), str(api_port), str(ui_port), str(debug_port)], cwd=repo, env=env, text=True, capture_output=True, timeout=90)
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        for process in (ui, api):
            process.terminate()
        for process in (ui, api):
            process.wait(timeout=10)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT operation,state FROM execution_journal ORDER BY id").fetchall() == [("copy", "success")] * 3 + [("quarantine", "success"), ("delete", "success")]

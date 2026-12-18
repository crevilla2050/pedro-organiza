"""Opt-in adversarial acceptance for the playback provider."""

import json
import math
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import time
import wave

from contextlib import closing
from pathlib import Path
from urllib.request import urlopen

import pytest

from backend.db_schema import initialize_schema
from backend.playlists.resolver import get_database_identity


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_url(url, process):
    for _ in range(150):
        if process.poll() is not None:
            raise AssertionError("Test server exited")

        try:
            with urlopen(url, timeout=1):
                return
        except OSError:
            time.sleep(0.1)

    raise AssertionError(f"Server did not start: {url}")


def create_tone(path, frequency):
    rate = 16000
    duration = 30

    frames = bytearray()

    for index in range(rate * duration):
        sample = int(
            4000 * math.sin(
                2 * math.pi * frequency * index / rate
            )
        )

        frames.extend(struct.pack("<h", sample))

    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(frames)


def create_catalog(root, name, frequencies):
    directory = root / name
    directory.mkdir()

    db = directory / "catalog.sqlite"

    with closing(sqlite3.connect(db)) as conn:
        initialize_schema(conn)
        database_id = get_database_identity(conn)

        for track_id, frequency in enumerate(frequencies, 1):
            audio = directory / f"{track_id}.wav"
            create_tone(audio, frequency)

            conn.execute(
                """
                INSERT INTO files (
                    id, original_path, bool_exists,
                    artist, album_artist, album,
                    title, track, size_bytes, duration
                )
                VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, 30)
                """,
                (
                    track_id,
                    str(audio),
                    "Artist A",
                    "Artist A",
                    "Test Album",
                    f"{name} Track {track_id}",
                    str(track_id),
                    audio.stat().st_size,
                ),
            )

        conn.commit()

    return {
        "path": str(db),
        "database_id": database_id,
    }


@pytest.mark.skipif(
    os.environ.get("PEDRO_RUN_BROWSER_TEST") != "1",
    reason="opt-in browser and loopback integration test",
)
def test_playback_provider_edge_cases(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    vite = repo / "music-ui/node_modules/.bin/vite"

    assert shutil.which("google-chrome")
    assert shutil.which("node")
    assert vite.exists()
    assert Path("/usr/share/nodejs/ws").exists()

    first = create_catalog(
        tmp_path, "First", (440, 660)
    )

    second = create_catalog(
        tmp_path, "Second", (880, 220)
    )

    assert first["database_id"] != second["database_id"]

    manifest = tmp_path / "catalogs.json"

    manifest.write_text(
        json.dumps({"first": first, "second": second}),
        encoding="utf-8",
    )

    config = tmp_path / "config" / "pedro"
    config.mkdir(parents=True)

    active = config / "active_db.json"

    active.write_text(
        json.dumps({"db_path": first["path"]}),
        encoding="utf-8",
    )

    snapshots = {
        file: file.read_bytes()
        for directory in ("First", "Second")
        for file in (tmp_path / directory).iterdir()
        if file.is_file()
    }

    api_port, ui_port, debug_port = free_port(), free_port(), free_port()

    assert len({api_port, ui_port, debug_port}) == 3

    env = dict(
        os.environ,
        XDG_CONFIG_HOME=str(config.parent),
        PYTHONDONTWRITEBYTECODE="1",
        VITE_API_BASE=f"http://127.0.0.1:{api_port}",
    )

    env.pop("MUSIC_DB", None)
    env.pop("PYTHONPATH", None)

    processes = []

    with (
        (tmp_path / "api.log").open("wb") as api_log,
        (tmp_path / "vite.log").open("wb") as vite_log,
    ):
        try:
            api = subprocess.Popen(
                [
                    sys.executable, "-m", "uvicorn",
                    "api:app",
                    "--host", "127.0.0.1",
                    "--port", str(api_port),
                ],
                cwd=repo,
                env=env,
                stdout=api_log,
                stderr=subprocess.STDOUT,
            )

            processes.append(api)

            ui = subprocess.Popen(
                [
                    str(vite),
                    "--config",
                    str(repo / "tests/browser/provider/vite.config.mjs"),
                    "--configLoader", "native",
                    "--host", "127.0.0.1",
                    "--port", str(ui_port),
                    "--strictPort",
                ],
                cwd=repo / "music-ui",
                env=env,
                stdout=vite_log,
                stderr=subprocess.STDOUT,
            )

            processes.append(ui)

            wait_url(
                f"http://127.0.0.1:{api_port}/startup/landing-status",
                api,
            )

            wait_url(
                f"http://127.0.0.1:{ui_port}/",
                ui,
            )

            result = subprocess.run(
                [
                    "node",
                    str(repo / "tests/browser/playback_provider.cjs"),
                    str(tmp_path),
                    str(api_port),
                    str(ui_port),
                    str(debug_port),
                ],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                timeout=240,
            )

            print(result.stdout)

            assert result.returncode == 0, (
                result.stdout
                + result.stderr
                + "\nAPI log:\n"
                + (tmp_path / "api.log").read_text(errors="replace")
            )

        finally:
            for process in reversed(processes):
                if process.poll() is None:
                    process.terminate()

            for process in reversed(processes):
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    for file, original in snapshots.items():
        assert file.read_bytes() == original

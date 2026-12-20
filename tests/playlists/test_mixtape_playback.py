import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from backend.db_schema import initialize_schema
from backend.playlists import mixtape
from cli import play_cli


@pytest.fixture
def playback_case(tmp_path):
    db = tmp_path / 'catalog.sqlite'
    audio = [tmp_path / 'one.wav', tmp_path / 'two.wav']
    for path in audio:
        path.write_bytes(('audio ' + path.name).encode())
    with sqlite3.connect(db) as conn:
        initialize_schema(conn)
        for i, path in enumerate([*audio, tmp_path / 'missing.wav'], 1):
            conn.execute('INSERT INTO files (id, original_path, artist, title, bool_exists) VALUES (?, ?, ?, ?, 1)', (i, str(path), 'Test', str(i)))
    with mixtape.catalog(str(db), write=True) as conn:
        identity = mixtape.get_database_identity(conn)
        mixtape.create(conn, 'Drive')
        mixtape.add(conn, 'Drive', identity, [3, 1, 3, 2, 1, 3])
    return db, audio


def test_cli_mixtape_order_repeats_missing_and_unchanged_audio(playback_case, tmp_path):
    db, audio = playback_case
    before = [hashlib.sha256(p.read_bytes()).hexdigest() for p in audio]
    config = tmp_path / 'config' / 'pedro'
    config.mkdir(parents=True)
    (config / 'active_db.json').write_text(json.dumps({'db_path': str(db)}))
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    player = bin_dir / 'ffplay'
    player.write_text('#!/bin/sh\nprintf "%s\\n" "$8" >> "$PEDRO_TEST_PLAY_LOG"\n')
    player.chmod(0o755)
    log = tmp_path / 'played.txt'
    env = dict(os.environ, XDG_CONFIG_HOME=str(config.parent), PATH=str(bin_dir) + os.pathsep + os.environ['PATH'], PEDRO_TEST_PLAY_LOG=str(log), PYTHONDONTWRITEBYTECODE='1')
    result = subprocess.run([sys.executable, '-m', 'cli.main', 'play', '--mixtape', 'Drive'], cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert [Path(path).name for path in log.read_text().splitlines()] == ['one.wav', 'two.wav', 'one.wav']
    assert result.stderr.count('Catalog track unavailable') == 3
    assert [hashlib.sha256(p.read_bytes()).hexdigest() for p in audio] == before


def test_membership_snapshot_survives_edit_and_catalog_switch_stops(playback_case, tmp_path, monkeypatch):
    db, _ = playback_case
    active = [str(db)]
    monkeypatch.setattr(play_cli, 'get_active_db', lambda: active[0])
    played = []
    def play(_player, path, **_kwargs):
        played.append(path.name)
        if len(played) == 1:
            with mixtape.catalog(str(db), write=True) as conn:
                entry_id = mixtape.show(conn, 'Drive')['entries'][-2]['entry_id']
                mixtape.remove(conn, 'Drive', entry_id)
        return 0
    monkeypatch.setattr(play_cli, 'play_file', play)
    assert play_cli.play_mixtape('unused', 'Drive') == 0
    assert played == ['one.wav', 'two.wav', 'one.wav']
    other = tmp_path / 'other.sqlite'
    with sqlite3.connect(other) as conn:
        initialize_schema(conn)
    played.clear()
    def switch(_player, path, **_kwargs):
        played.append(path.name)
        active[0] = str(other)
        return 0
    monkeypatch.setattr(play_cli, 'play_file', switch)
    with pytest.raises(RuntimeError, match='Active catalog changed'):
        play_cli.play_mixtape('unused', 'Drive')
    assert played == ['one.wav']


def test_no_playable_tracks_fails_explicitly(playback_case, monkeypatch, capsys):
    db, _ = playback_case
    with mixtape.catalog(str(db), write=True) as conn:
        mixtape.create(conn, 'Unavailable')
        mixtape.add(conn, 'Unavailable', mixtape.get_database_identity(conn), [3, 3])
    monkeypatch.setattr(play_cli, 'get_active_db', lambda: str(db))
    monkeypatch.setattr(play_cli, 'play_file', lambda *_, **_kwargs: pytest.fail('unavailable audio was played'))
    assert play_cli.play_mixtape('unused', 'Unavailable') == 1
    assert capsys.readouterr().err.count('Catalog track unavailable') == 2


def test_catalog_switch_stops_current_ffplay(playback_case, tmp_path):
    import time
    db, _ = playback_case
    other = tmp_path / 'other.sqlite'
    with sqlite3.connect(other) as conn:
        initialize_schema(conn)
    config = tmp_path / 'config' / 'pedro'
    config.mkdir(parents=True)
    selector = config / 'active_db.json'
    selector.write_text(json.dumps({'db_path': str(db)}))
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    started = tmp_path / 'started'
    player = bin_dir / 'ffplay'
    player.write_text('#!/bin/sh\necho ready > "$PEDRO_TEST_STARTED"\nexec sleep 30\n')
    player.chmod(0o755)
    env = dict(os.environ, XDG_CONFIG_HOME=str(config.parent), PATH=str(bin_dir) + os.pathsep + os.environ['PATH'], PEDRO_TEST_STARTED=str(started), PYTHONDONTWRITEBYTECODE='1')
    proc = subprocess.Popen([sys.executable, '-m', 'cli.main', 'play', '--mixtape', 'Drive'], cwd=Path(__file__).resolve().parents[2], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail('playback exited before starting')
            time.sleep(.05)
        assert started.exists()
        selector.write_text(json.dumps({'db_path': str(other)}))
        _, err = proc.communicate(timeout=6)
        assert proc.returncode == 2
        assert 'Active catalog changed during playback' in err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

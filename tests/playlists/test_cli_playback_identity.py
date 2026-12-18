import json
import sqlite3
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.db_schema import initialize_schema
from backend.playlists.resolver import get_database_identity
from cli import play_cli


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    root = tmp_path / "music"
    root.mkdir()

    paths = {
        name: root / f"{name}.mp3"
        for name in (
            "original",
            "moved",
            "portable",
            "reused",
            "missing",
        )
    }

    for name, path in paths.items():
        if name != "missing":
            path.write_bytes(name.encode("utf-8"))

    db_path = tmp_path / "catalog.sqlite"

    with sqlite3.connect(db_path) as conn:
        initialize_schema(conn)
        database_id = get_database_identity(conn)

        conn.executemany(
            """
            INSERT INTO files (
                id, original_path, bool_exists
            )
            VALUES (?, ?, ?)
            """,
            [
                (1, str(paths["original"]), 1),
                (2, str(paths["moved"]), 1),
                (3, str(paths["reused"]), 0),
                (4, str(paths["reused"]), 1),
                (5, str(paths["missing"]), 1),
            ],
        )

        conn.commit()

    conn.close()

    played = []
    database_requests = []

    def active_database():
        database_requests.append(True)
        return str(db_path)

    def fake_player(command, *, check):
        assert check is False
        assert command[0] == "/fake/ffplay"
        assert command[-2] == "-i"
        played.append(Path(command[-1]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(
        play_cli,
        "get_active_db",
        active_database,
    )

    monkeypatch.setattr(
        play_cli.shutil,
        "which",
        lambda name: "/fake/ffplay",
    )

    monkeypatch.setattr(
        play_cli.subprocess,
        "run",
        fake_player,
    )

    return SimpleNamespace(
        root=root,
        paths=paths,
        db_path=db_path,
        database_id=database_id,
        foreign_id=str(uuid4()),
        playlist_path=tmp_path / "playlist.json",
        played=played,
        database_requests=database_requests,
    )


def make_track(runtime, track_id=None, filename=None):
    track = {}

    if track_id is not None:
        track["id"] = track_id

    if filename is not None:
        track["root"] = runtime.root.as_posix()
        track["path"] = f"{filename}.mp3"

    return track


def run_playlist(runtime, tracks, database_id=None):
    playlist = {
        "schema": "pedro.playlist.v1",
        "tracks": tracks,
    }

    if database_id is not None:
        playlist["database_id"] = database_id

    runtime.playlist_path.write_text(
        json.dumps(playlist),
        encoding="utf-8",
    )

    return play_cli.handle_play(
        Namespace(
            file=str(runtime.playlist_path),
            filename=None,
        )
    )


@pytest.mark.parametrize(
    "track_id,supplied,expected",
    [
        (1, None, "original"),
        (2, "original", "moved"),
        (1, "portable", "original"),
        (4, None, "reused"),
    ],
)
def test_matching_catalog(
    runtime, track_id, supplied, expected
):
    result = run_playlist(
        runtime,
        [make_track(runtime, track_id, supplied)],
        runtime.database_id,
    )

    assert result == 0
    assert runtime.played == [runtime.paths[expected]]
    assert len(runtime.database_requests) == 1


@pytest.mark.parametrize("track_id", [3, 5, 999])
def test_matching_unavailable_id_never_falls_back(
    runtime, track_id, capsys
):
    result = run_playlist(
        runtime,
        [make_track(runtime, track_id, "portable")],
        runtime.database_id,
    )

    assert result == 1
    assert runtime.played == []
    assert "Catalog track unavailable" in capsys.readouterr().err


@pytest.mark.parametrize(
    "identity_mode",
    ["foreign", "absent", "disconnected"],
)
@pytest.mark.parametrize(
    "filename",
    ["portable", "missing", None],
)
def test_portable_resolution(
    runtime,
    monkeypatch,
    capsys,
    identity_mode,
    filename,
):
    if identity_mode == "foreign":
        database_id = runtime.foreign_id

    elif identity_mode == "absent":
        database_id = None

    else:
        database_id = runtime.database_id

        monkeypatch.setattr(
            play_cli,
            "get_active_db",
            lambda: None,
        )

    result = run_playlist(
        runtime,
        [make_track(runtime, 1, filename)],
        database_id,
    )

    captured = capsys.readouterr()

    if filename == "portable":
        assert result == 0
        assert runtime.played == [
            runtime.paths["portable"]
        ]
        assert "Using supplied path" in captured.err

    else:
        assert result == 1
        assert runtime.played == []
        assert "Catalog identity not established" in captured.err

    if identity_mode == "absent":
        assert runtime.database_requests == []

    elif identity_mode == "foreign":
        assert len(runtime.database_requests) == 1


@pytest.mark.parametrize(
    "identity_mode",
    ["matching", "foreign", "absent"],
)
def test_path_only_never_opens_database(
    runtime, monkeypatch, identity_mode
):
    def forbidden():
        pytest.fail("Unexpected database access")

    monkeypatch.setattr(
        play_cli,
        "get_active_db",
        forbidden,
    )

    database_id = {
        "matching": runtime.database_id,
        "foreign": runtime.foreign_id,
        "absent": None,
    }[identity_mode]

    result = run_playlist(
        runtime,
        [make_track(runtime, filename="portable")],
        database_id,
    )

    assert result == 0
    assert runtime.played == [runtime.paths["portable"]]


@pytest.mark.parametrize(
    "configured_path",
    ["missing", "relative", "empty", "invalid_type"],
)
def test_invalid_configured_database_fails_closed(
    runtime, monkeypatch, capsys, configured_path
):
    values = {
        "missing": str(
            runtime.root / "missing.sqlite"
        ),
        "relative": "catalog.sqlite",
        "empty": "",
        "invalid_type": 123,
    }

    monkeypatch.setattr(
        play_cli,
        "get_active_db",
        lambda: values[configured_path],
    )

    result = run_playlist(
        runtime,
        [make_track(runtime, 1, "portable")],
        runtime.database_id,
    )

    assert result == 2
    assert runtime.played == []
    assert "Playback error:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "corruption",
    ["version", "identity", "schema"],
)
def test_incompatible_database_fails_closed(
    runtime, capsys, corruption
):
    with sqlite3.connect(runtime.db_path) as conn:
        if corruption == "version":
            conn.execute(
                """
                UPDATE pedro_environment
                SET schema_version = 7
                """
            )

        elif corruption == "identity":
            conn.execute(
                """
                UPDATE pedro_environment
                SET database_id = 'invalid'
                """
            )

        else:
            conn.execute(
                "CREATE TABLE unexpected_table (id INTEGER)"
            )

        conn.commit()

    conn.close()

    before = runtime.db_path.read_bytes()

    result = run_playlist(
        runtime,
        [make_track(runtime, 1, "portable")],
        runtime.database_id,
    )

    assert result == 2
    assert runtime.played == []
    assert "Playback error:" in capsys.readouterr().err
    assert runtime.db_path.read_bytes() == before


def test_database_lookup_failure_never_retries(
    runtime, monkeypatch, capsys
):
    calls = []

    def failing_resolver(track, conn=None, **kwargs):
        calls.append((conn, kwargs))
        raise sqlite3.OperationalError(
            "Injected database lookup failure"
        )

    monkeypatch.setattr(
        play_cli,
        "resolve_track",
        failing_resolver,
    )

    result = run_playlist(
        runtime,
        [
            make_track(runtime, 1, "portable"),
            make_track(runtime, 2, "portable"),
        ],
        runtime.database_id,
    )

    assert result == 2
    assert runtime.played == []
    assert len(calls) == 1

    conn, kwargs = calls[0]

    assert conn is not None
    assert kwargs["database_id"] == runtime.database_id

    assert (
        "Injected database lookup failure"
        in capsys.readouterr().err
    )

    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_direct_audio_playback(runtime, monkeypatch):
    def forbidden():
        pytest.fail("Unexpected database access")

    monkeypatch.setattr(
        play_cli,
        "get_active_db",
        forbidden,
    )

    result = play_cli.handle_play(
        Namespace(
            file=None,
            filename=str(runtime.paths["original"]),
        )
    )

    assert result == 0
    assert runtime.played == [runtime.paths["original"]]


@pytest.mark.parametrize("with_identity", [False, True])
def test_empty_playlist(runtime, with_identity):
    database_id = (
        runtime.database_id if with_identity else None
    )

    result = run_playlist(
        runtime,
        [],
        database_id,
    )

    assert result == 0
    assert runtime.played == []
    assert runtime.database_requests == []


def test_read_only_database_connection(runtime):
    before = runtime.db_path.read_bytes()

    conn = play_cli.open_playback_db()

    try:
        assert conn.execute(
            "PRAGMA query_only"
        ).fetchone()[0] == 1

        # Disable query_only to verify that SQLite's
        # underlying URI connection is also read-only.
        conn.execute("PRAGMA query_only = OFF")

        with pytest.raises(sqlite3.OperationalError):
            conn.execute(
                """
                UPDATE files
                SET bool_exists = 0
                WHERE id = 1
                """
            )

    finally:
        conn.close()

    assert runtime.db_path.read_bytes() == before


def test_successful_playback_closes_database(
    runtime, monkeypatch
):
    connections = []
    original_resolver = play_cli.resolve_track

    def observing_resolver(track, conn=None, **kwargs):
        connections.append(conn)

        return original_resolver(
            track,
            conn,
            **kwargs,
        )

    monkeypatch.setattr(
        play_cli,
        "resolve_track",
        observing_resolver,
    )

    before = runtime.db_path.read_bytes()

    result = run_playlist(
        runtime,
        [
            {"id": 1},
            {"id": 2},
            {"id": 3},
            {"id": 4},
            {"id": 1},
        ],
        runtime.database_id,
    )

    assert result == 0

    assert runtime.played == [
        runtime.paths["original"],
        runtime.paths["moved"],
        runtime.paths["reused"],
        runtime.paths["original"],
    ]

    assert len(connections) == 5
    assert connections[0] is not None

    assert all(
        conn is connections[0]
        for conn in connections
    )

    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")

    assert runtime.db_path.read_bytes() == before

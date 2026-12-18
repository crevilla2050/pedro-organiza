import sqlite3
from copy import deepcopy
from uuid import uuid4

import pytest

from backend.db_schema import initialize_schema
from backend.playlists.contract import (
    PLAYLIST_SCHEMA,
    validate_playlist,
    transcode_roots,
)
from backend.playlists.resolver import (
    get_database_identity,
    resolve_track,
)


CATALOG_UNAVAILABLE = "Catalog track unavailable"
IDENTITY_UNKNOWN = "Catalog identity not established"
PATH_FALLBACK = (
    "Catalog identity not established. Using supplied path"
)


@pytest.fixture
def catalogs(tmp_path):
    root = tmp_path / "music"
    root.mkdir()

    paths = {
        name: root / f"{name}.mp3"
        for name in (
            "original",
            "moved",
            "foreign",
            "reused",
            "portable",
            "missing",
        )
    }

    for name, path in paths.items():
        if name != "missing":
            path.write_bytes(name.encode("utf-8"))

    first_path = tmp_path / "first.sqlite"
    second_path = tmp_path / "second.sqlite"

    first = sqlite3.connect(first_path)
    second = sqlite3.connect(second_path)

    try:
        initialize_schema(first)
        initialize_schema(second)

        first_id = get_database_identity(first)
        second_id = get_database_identity(second)

        assert first_id != second_id

        first.executemany(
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

        second.execute(
            """
            INSERT INTO files (
                id, original_path, bool_exists
            )
            VALUES (?, ?, ?)
            """,
            (1, str(paths["foreign"]), 1),
        )

        first.commit()
        second.commit()

        first.execute("PRAGMA query_only = ON")
        second.execute("PRAGMA query_only = ON")

        yield {
            "first": first,
            "second": second,
            "first_id": first_id,
            "second_id": second_id,
            "first_path": first_path,
            "second_path": second_path,
            "root": root,
            "paths": paths,
        }

    finally:
        first.close()
        second.close()


def make_track(catalogs, track_id=None, filename=None):
    track = {}

    if track_id is not None:
        track["id"] = track_id

    if filename is not None:
        track["root"] = catalogs["root"].as_posix()
        track["path"] = f"{filename}.mp3"

    return track


def make_playlist(tracks, **extra):
    return {
        "schema": PLAYLIST_SCHEMA,
        "tracks": tracks,
        **extra,
    }


def test_matching_catalog_active_track(catalogs):
    result = resolve_track(
        {"id": 1},
        catalogs["first"],
        database_id=catalogs["first_id"],
    )

    assert result == (
        catalogs["paths"]["original"],
        None,
    )


def test_matching_catalog_moved_track(catalogs):
    track = make_track(catalogs, 2, "original")

    result = resolve_track(
        track,
        catalogs["first"],
        database_id=catalogs["first_id"],
    )

    assert result == (
        catalogs["paths"]["moved"],
        None,
    )


def test_matching_catalog_conflicting_path(catalogs):
    track = make_track(catalogs, 1, "foreign")

    result = resolve_track(
        track,
        catalogs["first"],
        database_id=catalogs["first_id"],
    )

    assert result == (
        catalogs["paths"]["original"],
        None,
    )


def test_historical_id_never_resolves_reused_path(catalogs):
    track = make_track(catalogs, 3, "reused")

    result = resolve_track(
        track,
        catalogs["first"],
        database_id=catalogs["first_id"],
    )

    assert result == (None, CATALOG_UNAVAILABLE)


def test_new_active_id_resolves_reused_path(catalogs):
    result = resolve_track(
        {"id": 4},
        catalogs["first"],
        database_id=catalogs["first_id"],
    )

    assert result == (
        catalogs["paths"]["reused"],
        None,
    )


@pytest.mark.parametrize(
    "track_id",
    [999, 9223372036854775808],
)
def test_unknown_catalog_id_never_falls_back(
    catalogs, track_id
):
    track = make_track(catalogs, track_id, "portable")

    result = resolve_track(
        track,
        catalogs["first"],
        database_id=catalogs["first_id"],
    )

    assert result == (None, CATALOG_UNAVAILABLE)


def test_missing_catalog_file_never_falls_back(catalogs):
    track = make_track(catalogs, 5, "portable")

    result = resolve_track(
        track,
        catalogs["first"],
        database_id=catalogs["first_id"],
    )

    assert result == (None, CATALOG_UNAVAILABLE)


@pytest.mark.parametrize(
    "identity_mode",
    ["foreign", "absent", "disconnected"],
)
@pytest.mark.parametrize(
    "filename",
    ["portable", "missing", None],
)
def test_unestablished_identity(
    catalogs, identity_mode, filename
):
    track = make_track(catalogs, 1, filename)

    if identity_mode == "foreign":
        conn = catalogs["second"]
        database_id = catalogs["first_id"]

    elif identity_mode == "absent":
        conn = catalogs["first"]
        database_id = None

    else:
        conn = None
        database_id = catalogs["first_id"]

    result = resolve_track(
        track,
        conn,
        database_id=database_id,
    )

    if filename == "portable":
        assert result == (
            catalogs["paths"]["portable"],
            PATH_FALLBACK,
        )
    else:
        assert result == (None, IDENTITY_UNKNOWN)


@pytest.mark.parametrize(
    "identity_mode",
    ["matching", "foreign", "absent", "disconnected"],
)
def test_path_only_track(catalogs, identity_mode):
    track = make_track(catalogs, filename="portable")

    conn = catalogs["first"]

    if identity_mode == "matching":
        database_id = catalogs["first_id"]

    elif identity_mode == "foreign":
        database_id = catalogs["second_id"]

    elif identity_mode == "absent":
        database_id = None

    else:
        conn = None
        database_id = catalogs["first_id"]

    assert resolve_track(
        track,
        conn,
        database_id=database_id,
    ) == (
        catalogs["paths"]["portable"],
        None,
    )


def test_unavailable_path_only_track(catalogs):
    track = make_track(catalogs, filename="missing")

    assert resolve_track(track) == (
        None,
        "Song not found",
    )


@pytest.mark.parametrize(
    "invalid_id",
    [
        None,
        "",
        "not-a-uuid",
        123,
        True,
        "00000000-0000-0000-0000-000000000000",
        "ABCDEF12-3456-4789-ABCD-EF1234567890",
        "abcdef12-3456-1789-abcd-ef1234567890",
        "abcdef1234564789abcdef1234567890",
        "{abcdef12-3456-4789-abcd-ef1234567890}",
    ],
)
def test_contract_rejects_invalid_database_id(invalid_id):
    playlist = make_playlist(
        [{"id": 1}],
        database_id=invalid_id,
    )

    with pytest.raises(
        ValueError,
        match="Invalid playlist database_id",
    ):
        validate_playlist(playlist)


def test_contract_accepts_canonical_database_id():
    playlist = make_playlist(
        [{"id": 1}],
        database_id=str(uuid4()),
    )

    assert validate_playlist(playlist) == playlist


def test_contract_accepts_uuid_less_playlist():
    playlist = make_playlist([{"id": 1}])

    assert validate_playlist(playlist) == playlist


def test_resolver_rejects_invalid_playlist_identity(catalogs):
    track = make_track(catalogs, 1, "portable")

    with pytest.raises(ValueError):
        resolve_track(
            track,
            catalogs["first"],
            database_id="invalid",
        )


def test_invalid_catalog_identity_fails_closed(catalogs):
    conn = catalogs["first"]

    conn.execute("PRAGMA query_only = OFF")

    conn.execute(
        """
        UPDATE pedro_environment
        SET database_id = ?
        WHERE id = 1
        """,
        ("invalid",),
    )

    conn.commit()
    conn.execute("PRAGMA query_only = ON")

    track = make_track(catalogs, 1, "portable")

    with pytest.raises(
        RuntimeError,
        match="Invalid Pedro database identity",
    ):
        resolve_track(
            track,
            conn,
            database_id=catalogs["first_id"],
        )


def test_missing_environment_fails_closed(catalogs):
    conn = catalogs["first"]

    conn.execute("PRAGMA query_only = OFF")
    conn.execute("DELETE FROM pedro_environment")
    conn.commit()
    conn.execute("PRAGMA query_only = ON")

    track = make_track(catalogs, 1, "portable")

    with pytest.raises(
        RuntimeError,
        match="Invalid Pedro environment singleton",
    ):
        resolve_track(
            track,
            conn,
            database_id=catalogs["first_id"],
        )


def test_database_identity_query_error_propagates(catalogs):
    track = make_track(catalogs, 1, "portable")

    conn = sqlite3.connect(":memory:")

    try:
        with pytest.raises(sqlite3.OperationalError):
            resolve_track(
                track,
                conn,
                database_id=catalogs["first_id"],
            )
    finally:
        conn.close()


def test_catalog_track_query_error_propagates(catalogs):
    track = make_track(catalogs, 1, "portable")

    conn = sqlite3.connect(":memory:")

    try:
        conn.execute(
            """
            CREATE TABLE pedro_environment (
                id INTEGER,
                database_id TEXT
            )
            """
        )

        conn.execute(
            """
            INSERT INTO pedro_environment
            VALUES (1, ?)
            """,
            (catalogs["first_id"],),
        )

        with pytest.raises(sqlite3.OperationalError):
            resolve_track(
                track,
                conn,
                database_id=catalogs["first_id"],
            )
    finally:
        conn.close()


def test_transcode_preserves_database_identity(catalogs):
    old_root = catalogs["root"].as_posix()
    new_root = "/relocated/music"

    playlist = make_playlist(
        [
            make_track(catalogs, 1, "original"),
            make_track(catalogs, 2, "moved"),
            {"id": 4},
        ],
        database_id=catalogs["first_id"],
    )

    before = deepcopy(playlist)

    result, changed = transcode_roots(
        playlist,
        [(old_root, new_root)],
    )

    assert changed == 2
    assert result["database_id"] == catalogs["first_id"]
    assert result["schema"] == PLAYLIST_SCHEMA

    assert result["tracks"][0]["root"] == new_root
    assert result["tracks"][1]["root"] == new_root
    assert result["tracks"][2] == {"id": 4}

    assert playlist == before


def test_resolution_does_not_mutate_catalogs(catalogs):
    first_before = catalogs["first_path"].read_bytes()
    second_before = catalogs["second_path"].read_bytes()

    first_changes = catalogs["first"].total_changes
    second_changes = catalogs["second"].total_changes

    for conn in (catalogs["first"], catalogs["second"]):
        for track_id in (1, 2, 3, 4, 5, 999):
            track = make_track(
                catalogs,
                track_id,
                "portable",
            )

            before = deepcopy(track)

            for database_id in (
                catalogs["first_id"],
                catalogs["second_id"],
                None,
            ):
                resolve_track(
                    track,
                    conn,
                    database_id=database_id,
                )

            assert track == before

    assert catalogs["first"].total_changes == first_changes
    assert catalogs["second"].total_changes == second_changes

    assert catalogs["first_path"].read_bytes() == first_before
    assert catalogs["second_path"].read_bytes() == second_before

    assert not catalogs["first"].in_transaction
    assert not catalogs["second"].in_transaction

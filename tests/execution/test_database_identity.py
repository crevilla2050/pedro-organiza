"""Acceptance tests for persistent Pedro database identity."""

import sqlite3
from contextlib import closing
from uuid import uuid1, uuid4

import pytest

from backend.db_schema import (
    SCHEMA_VERSION,
    initialize_schema,
    schema_signature,
    validate_database_id,
    validate_schema,
)


def get_identity(conn):
    return conn.execute("""
        SELECT database_id
        FROM pedro_environment
        WHERE id = 1
    """).fetchone()[0]


def create_database(path):
    with closing(sqlite3.connect(path)) as conn:
        initialize_schema(conn)
        return get_identity(conn)


def test_new_database_has_canonical_uuid(tmp_path):
    identity = create_database(tmp_path / "catalog.sqlite")
    assert validate_database_id(identity) == identity


def test_independent_databases_have_distinct_identities(tmp_path):
    first = create_database(tmp_path / "first.sqlite")
    second = create_database(tmp_path / "second.sqlite")
    assert first != second


def test_identity_survives_reopening(tmp_path):
    path = tmp_path / "catalog.sqlite"
    identity = create_database(path)

    for _ in range(3):
        with closing(sqlite3.connect(path)) as conn:
            assert get_identity(conn) == identity


def test_validation_preserves_identity_and_database_bytes(tmp_path):
    path = tmp_path / "catalog.sqlite"
    identity = create_database(path)
    before = path.read_bytes()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
    )) as conn:
        for _ in range(3):
            assert validate_schema(conn) == SCHEMA_VERSION
            assert get_identity(conn) == identity

    assert path.read_bytes() == before


def test_backup_preserves_identity(tmp_path):
    source = tmp_path / "catalog.sqlite"
    backup = tmp_path / "backup.sqlite"

    identity = create_database(source)

    with closing(sqlite3.connect(source)) as src:
        with closing(sqlite3.connect(backup)) as dst:
            src.backup(dst)

    with closing(sqlite3.connect(backup)) as conn:
        assert validate_schema(conn) == SCHEMA_VERSION
        assert get_identity(conn) == identity


def test_relocation_preserves_identity(tmp_path):
    original = tmp_path / "catalog.sqlite"
    directory = tmp_path / "relocated"
    directory.mkdir()

    identity = create_database(original)
    destination = directory / "renamed.sqlite"

    original.rename(destination)

    with closing(sqlite3.connect(destination)) as conn:
        assert validate_schema(conn) == SCHEMA_VERSION
        assert get_identity(conn) == identity


@pytest.mark.parametrize("invalid", [
    "",
    "not-a-uuid",
    str(uuid4()).upper(),
    uuid4().hex,
    "{" + str(uuid4()) + "}",
    str(uuid1()),
    "00000000-0000-0000-0000-000000000000",
])
def test_invalid_identity_is_rejected_without_repair(
    tmp_path, invalid
):
    path = tmp_path / "invalid.sqlite"
    create_database(path)

    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""
            UPDATE pedro_environment
            SET database_id = ?
            WHERE id = 1
        """, (invalid,))
        conn.commit()

    before = path.read_bytes()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
    )) as conn:
        with pytest.raises(
            RuntimeError,
            match="Invalid Pedro database identity",
        ):
            validate_schema(conn)

    assert path.read_bytes() == before


def test_null_identity_is_rejected_by_schema(tmp_path):
    path = tmp_path / "catalog.sqlite"
    identity = create_database(path)

    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("""
                UPDATE pedro_environment
                SET database_id = NULL
                WHERE id = 1
            """)
        conn.rollback()
        assert get_identity(conn) == identity


def test_missing_environment_is_not_recreated(tmp_path):
    path = tmp_path / "catalog.sqlite"
    create_database(path)

    # Deliberate corruption of a disposable test database.
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM pedro_environment")
        conn.commit()

    before = path.read_bytes()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
    )) as conn:
        with pytest.raises(
            RuntimeError,
            match="Invalid Pedro environment singleton",
        ):
            validate_schema(conn)

    assert path.read_bytes() == before


def test_previous_schema_version_is_rejected(tmp_path):
    path = tmp_path / "old-version.sqlite"
    create_database(path)

    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""
            UPDATE pedro_environment
            SET schema_version = ?
            WHERE id = 1
        """, (SCHEMA_VERSION - 1,))
        conn.commit()

    before = path.read_bytes()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
    )) as conn:
        with pytest.raises(
            RuntimeError,
            match="Unsupported schema version",
        ):
            validate_schema(conn)

    assert path.read_bytes() == before


def test_schema_signature_is_independent_of_identity():
    with closing(sqlite3.connect(":memory:")) as first:
        with closing(sqlite3.connect(":memory:")) as second:
            initialize_schema(first)
            initialize_schema(second)

            assert get_identity(first) != get_identity(second)
            assert schema_signature(first) == schema_signature(second)


def test_reinitialization_cannot_replace_identity(tmp_path):
    path = tmp_path / "catalog.sqlite"
    identity = create_database(path)
    before = path.read_bytes()

    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(
            RuntimeError,
            match="Database is not empty",
        ):
            initialize_schema(conn)

        assert get_identity(conn) == identity

    assert path.read_bytes() == before


def test_startup_inspection_exposes_identity(tmp_path):
    from backend.startup_service import inspect_pedro_db

    path = tmp_path / "catalog.sqlite"
    identity = create_database(path)
    before = path.read_bytes()

    result = inspect_pedro_db(str(path))

    assert result["is_compatible"] is True
    assert result["environment"]["database_id"] == identity
    assert path.read_bytes() == before


@pytest.fixture
def isolated_runtime(tmp_path, monkeypatch):
    from backend import db_state, lock_service

    config = tmp_path / "config"
    config.mkdir()

    locks = config / "locks"
    locks.mkdir()

    monkeypatch.setattr(db_state, "CONFIG_DIR", config)
    monkeypatch.setattr(
        db_state,
        "ACTIVE_DB_FILE",
        config / "active_db.json",
    )
    monkeypatch.setattr(lock_service, "LOCK_DIR", locks)
    monkeypatch.setattr(lock_service, "_OWNED_LOCKS", {})

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MUSIC_DB", raising=False)

    return config


def test_scanner_initializes_database_identity(
    tmp_path, isolated_runtime
):
    from backend.consolidate_music import analyze_files

    source = tmp_path / "source"
    library = tmp_path / "library"
    source.mkdir()
    library.mkdir()

    path = tmp_path / "scanner.sqlite"

    analyze_files(
        src=str(source),
        lib=str(library),
        db_path=str(path),
        db_mode="schema-only",
    )

    with closing(sqlite3.connect(path)) as conn:
        identity = get_identity(conn)
        assert validate_database_id(identity) == identity
        assert validate_schema(conn) == SCHEMA_VERSION

    assert not list((isolated_runtime / "locks").iterdir())


def test_full_scan_preserves_database_identity(
    tmp_path, isolated_runtime
):
    from backend.consolidate_music import analyze_files

    source = tmp_path / "source"
    library = tmp_path / "library"
    source.mkdir()
    library.mkdir()

    path = tmp_path / "scanner.sqlite"
    identity = create_database(path)

    # Create a valid, disposable WAV recording.
    import wave

    audio = source / "identity-test.wav"

    with wave.open(str(audio), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(44100)
        stream.writeframes(b"\x00\x00" * 44100)

    for _ in range(2):
        analyze_files(
            src=str(source),
            lib=str(library),
            db_path=str(path),
            db_mode="full",
            with_fingerprint=False,
            search_covers=False,
            create_actions=False,
        )

        with closing(sqlite3.connect(path)) as conn:
            assert get_identity(conn) == identity
            assert validate_schema(conn) == SCHEMA_VERSION

            assert conn.execute("""
                SELECT COUNT(*)
                FROM files
                WHERE bool_exists = 1
            """).fetchone()[0] == 1

        assert not list((isolated_runtime / "locks").iterdir())

    assert audio.is_file()


def test_activation_initializes_database_identity(
    tmp_path, isolated_runtime
):
    from backend.startup_service import activate_pedro_db
    from backend.db_state import get_active_db
    from dotenv import dotenv_values

    path = tmp_path / "activated.sqlite"

    result = activate_pedro_db(str(path))

    assert result["status"] == "ok"
    assert result["active_db_path"] == str(path)
    assert get_active_db() == str(path)

    assert dotenv_values(tmp_path / ".env")["MUSIC_DB"] == str(path)

    with closing(sqlite3.connect(path)) as conn:
        identity = get_identity(conn)
        assert validate_database_id(identity) == identity
        assert validate_schema(conn) == SCHEMA_VERSION


def test_activation_preserves_database_identity(
    tmp_path, isolated_runtime
):
    from backend.startup_service import activate_pedro_db
    from backend.db_state import get_active_db

    first = tmp_path / "first.sqlite"
    second = tmp_path / "second.sqlite"

    first_id = create_database(first)
    second_id = create_database(second)

    assert first_id != second_id

    for path, identity in [
        (first, first_id),
        (second, second_id),
        (first, first_id),
    ]:
        before = path.read_bytes()

        result = activate_pedro_db(str(path))

        assert result["status"] == "ok"
        assert get_active_db() == str(path)

        with closing(sqlite3.connect(path)) as conn:
            assert get_identity(conn) == identity

        assert path.read_bytes() == before


def test_v7_structural_schema_is_rejected_without_modification(
    tmp_path, isolated_runtime
):
    from backend.db_schema import SCHEMA_SQL
    from backend.startup_service import (
        inspect_pedro_db,
        activate_pedro_db,
    )
    from backend.db_state import get_active_db
    from datetime import datetime, timezone

    path = tmp_path / "legacy-v7.sqlite"

    # Reconstruct the previous schema by reversing the
    # sole structural change introduced in schema v8.
    column = "        database_id TEXT NOT NULL,\n"

    assert SCHEMA_SQL.count(column) == 1

    legacy_sql = SCHEMA_SQL.replace(column, "", 1)

    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(legacy_sql)

        now = datetime.now(timezone.utc).isoformat()

        conn.execute("""
            INSERT INTO pedro_environment (
                id,
                schema_version,
                created_at,
                last_update
            )
            VALUES (1, 7, ?, ?)
        """, (now, now))

        conn.commit()

    before = path.read_bytes()

    result = inspect_pedro_db(str(path))

    assert result["is_compatible"] is False
    assert result["schema"]["schema_version"] == 7

    with pytest.raises(RuntimeError):
        activate_pedro_db(str(path))

    assert get_active_db() is None
    assert not (tmp_path / ".env").exists()
    assert path.read_bytes() == before

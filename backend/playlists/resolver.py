import sqlite3
from pathlib import Path

from backend.db_schema import (
    validate_database_id,
    validate_schema,
)


def open_catalog_readonly(db_path):
    """Open and validate an existing catalog read-only."""
    if not isinstance(db_path, str) or not db_path:
        raise ValueError("Invalid active database path")

    path = Path(db_path)

    if not path.is_absolute() or not path.is_file():
        raise ValueError("Active database not found")

    conn = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
    )

    try:
        conn.execute("PRAGMA query_only=ON")
        validate_schema(conn)

    except BaseException:
        conn.close()
        raise

    return conn


def validate_track_path(filename, require_absolute=True):
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Track path must be a non-empty string")

    path = Path(filename)

    if require_absolute and not path.is_absolute():
        raise ValueError(f"Track path must be absolute: {path}")

    path = path.expanduser().resolve(strict=True)

    if not path.is_file():
        raise ValueError(f"Not a regular file: {path}")

    return path


def resolve_playlist_path(track):
    """
    Resolve a root/relative-path pair on the local filesystem.
    Return None when the track is unavailable.
    """
    if "root" not in track or "path" not in track:
        return None

    try:
        root = Path(track["root"])

        if not root.is_absolute():
            return None

        root = root.resolve(strict=True)

        if not root.is_dir():
            return None

        candidate = (root / track["path"]).resolve(strict=True)

        if not candidate.is_relative_to(root):
            return None

        if not candidate.is_file():
            return None

        return candidate

    except (OSError, ValueError, RuntimeError):
        return None


def get_database_identity(conn):
    """Read and validate the identity of an open catalog."""

    rows = conn.execute("""
        SELECT id, database_id
        FROM pedro_environment
    """).fetchall()

    if len(rows) != 1 or rows[0][0] != 1:
        raise RuntimeError(
            "Invalid Pedro environment singleton"
        )

    try:
        return validate_database_id(rows[0][1])
    except ValueError as error:
        raise RuntimeError(
            "Invalid Pedro database identity"
        ) from error


def resolve_database_path(track_id, conn):
    """
    Resolve a track ID to its recorded database path.
    """
    if conn is None or track_id is None:
        return None

    if track_id > 9223372036854775807:
        return None

    row = conn.execute(
        """
        SELECT original_path
        FROM files
        WHERE id = ?
          AND bool_exists = 1
        """,
        (track_id,),
    ).fetchone()

    if not row or not row[0]:
        return None

    path = Path(row[0])

    if not path.is_absolute():
        return None

    return path


def available_file(path):
    if path is None:
        return None

    try:
        return validate_track_path(str(path))
    except (OSError, ValueError, RuntimeError):
        return None


def resolve_track(track, conn=None, *, database_id=None):
    """
    Resolve one structurally validated playlist entry.

    database_id identifies the playlist's originating catalog.

    Numeric IDs are authoritative only when the playlist UUID
    matches the open catalog UUID.

    Returns:
        (resolved_path, warning)

    Database errors propagate to the caller.
    """

    track_id = track.get("id")

    if database_id is not None:
        validate_database_id(database_id)

    if (
        track_id is not None
        and database_id is not None
        and conn is not None
    ):
        active_database_id = get_database_identity(conn)

        if database_id == active_database_id:
            database_path = resolve_database_path(
                track_id,
                conn,
            )

            resolved = available_file(database_path)

            if resolved is not None:
                return resolved, None

            # Catalog identity is authoritative.
            # Never substitute a file at an old supplied path.
            return None, "Catalog track unavailable"

    # No authoritative catalog identity:
    # only an explicit filesystem location may be used.
    supplied_path = resolve_playlist_path(track)

    if supplied_path is not None:
        if track_id is not None:
            return (
                supplied_path,
                "Catalog identity not established. "
                "Using supplied path",
            )

        return supplied_path, None

    if track_id is not None:
        return None, "Catalog identity not established"

    return None, "Song not found"

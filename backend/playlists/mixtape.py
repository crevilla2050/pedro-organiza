"""Persistent, catalog-bound mixtapes using the existing playlist tables."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from backend.db_schema import validate_database_id, validate_schema
from backend.playlists.resolver import available_file, get_database_identity, resolve_database_path

SCHEMA = "pedro.mixtape.v1"
MAX_ID = 9223372036854775807


def _name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Mixtape name must be a non-empty string")
    return value


def _positive_id(value, field):
    if type(value) is not int or not 1 <= value <= MAX_ID:
        raise ValueError(f"{field} must be a positive SQLite integer")
    return value


def validate_manifest(data):
    """Validate syntax only; valid entries may reference multiple catalogs."""
    if not isinstance(data, dict) or set(data) - {"schema", "name", "metadata", "entries"}:
        raise ValueError("Invalid or unsupported Mixtape fields")
    if data.get("schema") != SCHEMA:
        raise ValueError("Unsupported Mixtape schema")
    _name(data.get("name"))
    metadata = data.get("metadata", {})
    if not isinstance(metadata, dict) or set(metadata) - {"description"}:
        raise ValueError("Unsupported Mixtape metadata")
    if "description" in metadata and not isinstance(metadata["description"], str):
        raise ValueError("Mixtape description must be a string")
    entries = data.get("entries")
    if not isinstance(entries, list):
        raise ValueError("Mixtape entries must be an array")
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or set(entry) != {"database_id", "file_id"}:
            raise ValueError(f"Entry {number} requires only database_id and file_id")
        try:
            validate_database_id(entry["database_id"])
            _positive_id(entry["file_id"], "file_id")
        except ValueError as error:
            raise ValueError(f"Entry {number}: {error}") from error
    return data


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def load_manifest(filename):
    with Path(filename).open(encoding="utf-8") as stream:
        return validate_manifest(json.load(stream, object_pairs_hook=_unique_object, parse_constant=_invalid_constant))


@contextmanager
def catalog(db_path, *, write=False, check_same_thread=True):
    if not isinstance(db_path, str) or not db_path:
        raise ValueError("Active database is not configured")
    path = Path(db_path)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("Active database not found")
    conn = sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, isolation_level=None, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("Could not enable foreign keys")
        if not write:
            conn.execute("PRAGMA query_only=ON")
        validate_schema(conn)
        if not write:
            conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn, expected_database_id=None):
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("Mixtape writes require foreign keys")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if expected_database_id is not None and get_database_identity(conn) != expected_database_id:
            raise ValueError("DATABASE_IDENTITY_MISMATCH")
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _now():
    return datetime.now(timezone.utc).isoformat()


def _playlist(conn, name):
    if type(name) is int:
        row = conn.execute("SELECT id, name, description, created_at, last_update FROM playlists WHERE id=?", (_positive_id(name, "mixtape_id"),)).fetchone()
    else:
        row = conn.execute("SELECT id, name, description, created_at, last_update FROM playlists WHERE name=?", (_name(name),)).fetchone()
    if row is None:
        raise ValueError("Mixtape not found")
    return row


def _insert(conn, name, description):
    _name(name)
    if description is not None and not isinstance(description, str):
        raise ValueError("Mixtape description must be a string")
    now = _now()
    return conn.execute("INSERT INTO playlists (name, description, created_at, last_update) VALUES (?, ?, ?, ?)", (name, description, now, now)).lastrowid


def _touch(conn, playlist_id):
    conn.execute("UPDATE playlists SET last_update=? WHERE id=?", (_now(), playlist_id))


def _validate_references(conn, entries):
    active = get_database_identity(conn)
    foreign = [i for i, entry in enumerate(entries, 1) if entry["database_id"] != active]
    if foreign:
        raise ValueError("Foreign database references are unsupported (entries: " + ", ".join(map(str, foreign)) + ")")
    missing = [i for i, entry in enumerate(entries, 1) if conn.execute("SELECT 1 FROM files WHERE id=?", (entry["file_id"],)).fetchone() is None]
    if missing:
        raise ValueError("Unknown catalog references (entries: " + ", ".join(map(str, missing)) + ")")
    return active


def create(conn, name, description=None, *, expected_database_id=None):
    with transaction(conn, expected_database_id):
        playlist_id = _insert(conn, name, description)
    return {"id": playlist_id, "name": name}


def list_mixtapes(conn):
    return [dict(row) for row in conn.execute("SELECT p.id, p.name, p.description, p.created_at, p.last_update, COUNT(t.id) AS entry_count FROM playlists p LEFT JOIN playlist_tracks t ON t.playlist_id=p.id GROUP BY p.id ORDER BY p.name COLLATE NOCASE, p.id")]


def _available_audio(conn, file_id):
    path = available_file(resolve_database_path(file_id, conn))
    if path is None:
        return False
    try:
        with path.open("rb"):
            return True
    except OSError:
        return False


def show(conn, name):
    row = _playlist(conn, name)
    database_id = get_database_identity(conn)
    entries = []
    for item in conn.execute("SELECT t.id AS entry_id, t.position, t.file_id, f.id AS actual_id, f.original_path, f.bool_exists, f.artist, f.album, f.title FROM playlist_tracks t LEFT JOIN files f ON f.id=t.file_id WHERE t.playlist_id=? ORDER BY t.position, t.id", (row["id"],)):
        entry = dict(item)
        if entry.pop("actual_id") is None:
            status = "missing_catalog_record"
        elif not entry["bool_exists"]:
            status = "not_in_library"
        else:
            status = "available" if _available_audio(conn, entry["file_id"]) else "missing_or_unreadable"
        entry["database_id"] = database_id
        entry["availability"] = status
        entries.append(entry)
    return {**dict(row), "database_id": database_id, "entries": entries}


def rename(conn, name, new_name, *, expected_database_id=None):
    _name(new_name)
    with transaction(conn, expected_database_id):
        row = _playlist(conn, name)
        conn.execute("UPDATE playlists SET name=?, last_update=? WHERE id=?", (new_name, _now(), row["id"]))
    return {"id": row["id"], "name": new_name}


def duplicate(conn, name, new_name, *, expected_database_id=None):
    with transaction(conn, expected_database_id):
        row = _playlist(conn, name)
        playlist_id = _insert(conn, new_name, row["description"])
        conn.execute("INSERT INTO playlist_tracks (playlist_id, file_id, position) SELECT ?, file_id, position FROM playlist_tracks WHERE playlist_id=? ORDER BY position, id", (playlist_id, row["id"]))
    return {"id": playlist_id, "name": new_name}


def add(conn, name, database_id, file_ids, *, expected_database_id=None):
    validate_database_id(database_id)
    if not file_ids:
        raise ValueError("At least one file ID is required")
    entries = [{"database_id": database_id, "file_id": _positive_id(value, "file_id")} for value in file_ids]
    with transaction(conn, expected_database_id):
        row = _playlist(conn, name)
        _validate_references(conn, entries)
        position = conn.execute("SELECT COALESCE(MAX(position), 0) FROM playlist_tracks WHERE playlist_id=?", (row["id"],)).fetchone()[0]
        if position > MAX_ID - len(entries):
            raise ValueError("Mixtape position limit exceeded")
        for entry in entries:
            position += 1
            conn.execute("INSERT INTO playlist_tracks (playlist_id, file_id, position) VALUES (?, ?, ?)", (row["id"], entry["file_id"], position))
        _touch(conn, row["id"])
    return {"added": len(entries)}


def _set_positions(conn, playlist_id, entry_ids):
    if not entry_ids:
        return
    maximum = conn.execute("SELECT MAX(position) FROM playlist_tracks WHERE playlist_id=?", (playlist_id,)).fetchone()[0]
    if maximum > (MAX_ID - len(entry_ids) - 1) // 2:
        raise ValueError("Mixtape position limit exceeded")
    offset = maximum + len(entry_ids) + 1
    conn.execute("UPDATE playlist_tracks SET position=position+? WHERE playlist_id=?", (offset, playlist_id))
    for position, entry_id in enumerate(entry_ids, 1):
        conn.execute("UPDATE playlist_tracks SET position=? WHERE playlist_id=? AND id=?", (position, playlist_id, entry_id))


def remove(conn, name, entry_id, *, expected_database_id=None):
    _positive_id(entry_id, "entry_id")
    with transaction(conn, expected_database_id):
        row = _playlist(conn, name)
        if not conn.execute("DELETE FROM playlist_tracks WHERE playlist_id=? AND id=?", (row["id"], entry_id)).rowcount:
            raise ValueError("Mixtape entry not found")
        ids = [r[0] for r in conn.execute("SELECT id FROM playlist_tracks WHERE playlist_id=? ORDER BY position, id", (row["id"],))]
        _set_positions(conn, row["id"], ids)
        _touch(conn, row["id"])
    return {"removed": entry_id}


def reorder(conn, name, entry_id, to_position, *, expected_database_id=None):
    _positive_id(entry_id, "entry_id")
    _positive_id(to_position, "to_position")
    with transaction(conn, expected_database_id):
        row = _playlist(conn, name)
        ids = [r[0] for r in conn.execute("SELECT id FROM playlist_tracks WHERE playlist_id=? ORDER BY position, id", (row["id"],))]
        if entry_id not in ids:
            raise ValueError("Mixtape entry not found")
        if to_position > len(ids):
            raise ValueError("Position exceeds Mixtape length")
        ids.remove(entry_id)
        ids.insert(to_position - 1, entry_id)
        _set_positions(conn, row["id"], ids)
        _touch(conn, row["id"])
    return {"entry_id": entry_id, "position": to_position}


def delete(conn, name, *, expected_database_id=None):
    with transaction(conn, expected_database_id):
        row = _playlist(conn, name)
        conn.execute("DELETE FROM playlists WHERE id=?", (row["id"],))
    return {"deleted": row["name"]}


def export_manifest(conn, name):
    row = _playlist(conn, name)
    database_id = get_database_identity(conn)
    entries = [{"database_id": database_id, "file_id": item[0]} for item in conn.execute("SELECT file_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position, id", (row["id"],))]
    metadata = {} if row["description"] is None else {"description": row["description"]}
    return validate_manifest({"schema": SCHEMA, "name": row["name"], "metadata": metadata, "entries": entries})


def import_manifest(conn, data, name=None, *, expected_database_id=None):
    validate_manifest(data)
    target = _name(data["name"] if name is None else name)
    entries = data["entries"]
    with transaction(conn, expected_database_id):
        _validate_references(conn, entries)
        playlist_id = _insert(conn, target, data.get("metadata", {}).get("description"))
        for position, entry in enumerate(entries, 1):
            conn.execute("INSERT INTO playlist_tracks (playlist_id, file_id, position) VALUES (?, ?, ?)", (playlist_id, entry["file_id"], position))
    return {"id": playlist_id, "name": target, "imported": len(entries)}

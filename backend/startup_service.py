# backend/startup_service.py

import os
import sqlite3
from pathlib import Path
from typing import Dict, Any, List

from backend.consolidate_music import (
    ensure_metadata_columns,
    ensure_normalized_columns,
    ensure_alias_views,
    create_db,
    _update_env,
)
from backend.normalization import normalize_text

# -------------------------------------------------
# Helpers
# -------------------------------------------------

def _open_db(db_path: str) -> sqlite3.Connection:
    """Open an existing database for inspection only."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn
    except BaseException:
        conn.close()
        raise


def _table_exists(c, name: str) -> bool:
    row = c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _view_exists(c, name: str) -> bool:
    row = c.execute(
        "SELECT name FROM sqlite_master WHERE type='view' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _columns_in_table(c, table: str) -> List[str]:
    rows = c.execute(f"PRAGMA table_info({table})").fetchall()
    return [r["name"] for r in rows]


# -------------------------------------------------
# 1. Inspect DB (read-only)
# -------------------------------------------------

def inspect_pedro_db(db_path: str) -> Dict[str, Any]:
    """Inspect database compatibility without modifying the database."""
    from backend.db_schema import SCHEMA_VERSION, validate_schema

    result = {
        "is_valid_path": False,
        "is_valid_sqlite": False,
        "is_pedro_db": False,
        "is_compatible": False,
        "can_initialize": False,
        "tables": {},
        "counts": {},
        "schema": {
            "expected_version": SCHEMA_VERSION,
            "schema_version": None,
            "existing_columns": [],
            "missing_metadata_columns": [],
            "missing_normalized_columns": [],
            "missing_views": [],
            "needs_migration": False,
        },
        "environment": None,
        "warnings": [],
    }

    if not db_path:
        result["warnings"].append("NO_PATH_PROVIDED")
        return result

    p = Path(db_path)

    if not p.exists():
        result["warnings"].append("PATH_NOT_FOUND")
        return result

    if not p.is_file():
        result["warnings"].append("PATH_NOT_FILE")
        return result

    result["is_valid_path"] = True

    try:
        conn = _open_db(db_path)
    except (sqlite3.Error, OSError) as exc:
        result["warnings"].append("CANNOT_OPEN_DATABASE")
        result["error"] = str(exc)
        return result

    try:
        c = conn.cursor()

        objects = c.execute("""
            SELECT type, name
            FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%'
        """).fetchall()

        result["is_valid_sqlite"] = True

        if not objects:
            result["can_initialize"] = True
            result["warnings"].append("EMPTY_DATABASE")
            return result

        core_tables = [
            "files",
            "actions",
            "album_art",
            "genres",
            "file_genres",
            "pedro_environment",
        ]

        result["tables"] = {
            name: _table_exists(c, name)
            for name in core_tables
        }

        if result["tables"]["pedro_environment"]:
            try:
                row = c.execute("""
                    SELECT schema_version
                    FROM pedro_environment
                    WHERE id = 1
                """).fetchone()

                if row:
                    result["schema"]["schema_version"] = row[0]

            except sqlite3.Error:
                result["warnings"].append(
                    "CANNOT_READ_ENVIRONMENT"
                )

        try:
            version = validate_schema(conn)
        except RuntimeError as exc:
            result["warnings"].append("INCOMPATIBLE_SCHEMA")
            result["error"] = str(exc)
            return result

        result["is_pedro_db"] = True
        result["is_compatible"] = True
        result["schema"]["schema_version"] = version

        result["schema"]["existing_columns"] = (
            _columns_in_table(c, "files")
        )

        result["counts"]["tracks"] = c.execute(
            "SELECT COUNT(*) FROM files"
        ).fetchone()[0]

        result["counts"]["actions"] = c.execute(
            "SELECT COUNT(*) FROM actions"
        ).fetchone()[0]

        row = c.execute("""
            SELECT source_root, library_root, database_id,
                   schema_version, created_at, last_update
            FROM pedro_environment
            WHERE id = 1
        """).fetchone()

        result["environment"] = dict(row)

        return result

    except sqlite3.Error as exc:
        result["is_pedro_db"] = False
        result["is_compatible"] = False
        result["warnings"].append("DATABASE_INSPECTION_FAILED")
        result["error"] = str(exc)
        return result

    finally:
        conn.close()


# -------------------------------------------------
# 2. Dry-run migration (no mutations)
# -------------------------------------------------

def dry_run_migration(db_path: str) -> Dict[str, Any]:
    """Compatibility report; automatic migrations are disabled."""
    info = inspect_pedro_db(db_path)

    return {
        "upgrade_needed": False,
        "operations": [],
        "is_destructive": False,
        "migration_supported": False,
        "is_compatible": info["is_compatible"],
        "can_initialize": info["can_initialize"],
        "schema": info["schema"],
        "warnings": info["warnings"],
        "error": info.get("error"),
    }


# -------------------------------------------------
# 3. Activate DB (this mutates state)
# -------------------------------------------------

def activate_pedro_db(db_path: str) -> Dict[str, Any]:
    """Initialize or validate a database before making it active."""
    if not db_path:
        raise RuntimeError("NO_PATH_PROVIDED")

    resolved = str(Path(db_path).resolve())

    conn = create_db(resolved)
    conn.close()

    from backend.db_state import set_active_db

    set_active_db(resolved)

    return {
        "status": "ok",
        "active_db_path": resolved,
    }

# -------------------------------------------------
# 4. Rescan DB (re-ingest tags / normalize / etc.)
# -------------------------------------------------

from backend.consolidate_music import analyze_files, resolve_env_path, resolve_database_path


def rescan_pedro_db(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Re-run consolidate_music.analyze_files on the current active DB.

    This is used when:
    - User imported an existing DB
    - External tag edits happened
    - User wants to refresh tags / normalization without recreating DB
    """

    if "src" not in payload:
        return {
            "status": "error",
            "error": "SRC_NOT_PROVIDED",
        }

    src = payload["src"]
    db_mode = payload.get("db_mode", "full")
    progress = bool(payload.get("progress", False))

    # Resolve current active paths from .env
    lib = resolve_env_path("MUSIC_LIB")
    db_path = resolve_database_path()

    analyze_files(
        src=src,
        lib=lib,
        db_path=db_path,
        db_mode=db_mode,
        progress=progress,
    )

    return {
        "status": "ok",
        "db_path": db_path,
        "db_mode": db_mode,
        "progress": progress,
    }

# -------------------------------------------------
# 4. Inspect Source Folder (read-only)
# -------------------------------------------------

def inspect_source_path(src_path: str) -> Dict[str, Any]:
    """
    Inspect a candidate source music folder without mutating anything.

    Checks:
    - path exists
    - is directory
    - readable
    - contains audio files
    """

    result: Dict[str, Any] = {
        "is_valid_path": False,
        "is_directory": False,
        "is_readable": False,
        "audio_file_count": 0,
        "warnings": [],
        "is_acceptable": False,
    }

    if not src_path:
        result["warnings"].append("NO_PATH_PROVIDED")
        return result

    p = Path(src_path)

    if not p.exists():
        result["warnings"].append("PATH_NOT_FOUND")
        return result

    result["is_valid_path"] = True

    if not p.is_dir():
        result["warnings"].append("PATH_NOT_DIRECTORY")
        return result

    result["is_directory"] = True

    # Check readability
    try:
        test_iter = next(p.iterdir(), None)
        result["is_readable"] = True
    except Exception:
        result["warnings"].append("PERMISSION_DENIED")
        return result

    # Count audio files (light scan, fast)
    AUDIO_EXTS = {".mp3", ".flac", ".ogg", ".m4a", ".aac", ".wav", ".aiff"}

    count = 0
    try:
        if '.deleted_files' in p.parts:
            return result
        for root, dirs, files in os.walk(p):
            dirs[:] = [name for name in dirs if name != '.deleted_files']
            for name in files:
                if Path(name).suffix.lower() in AUDIO_EXTS:
                    count += 1
    except Exception:
        result["warnings"].append("SCAN_FAILED")
        return result

    result["audio_file_count"] = count

    if count == 0:
        result["warnings"].append("NO_AUDIO_FILES")
        return result

    # If we reached here, this is acceptable
    result["is_acceptable"] = True

    return result


# -------------------------------------------------
# 5. Inspect Target Directory (read-only safety check)
# -------------------------------------------------

def _is_relative_to(child: Path, parent: Path) -> bool:
    """
    Return True if child is inside parent (after resolve).
    Compatible with Python <3.9.
    """
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def inspect_target_dir(src: str, dst: str) -> Dict[str, Any]:
    """
    Inspect a target directory for safety.

    Enforces:
    - dst exists or can be created
    - dst is directory
    - dst is writable (or parent is writable)
    - dst != src
    - dst not inside src
    - src not inside dst
    """

    result: Dict[str, Any] = {
        "is_valid_path": False,
        "is_directory": False,
        "is_writable": False,
        "exists": False,
        "is_empty": None,

        "is_same_as_source": False,
        "is_inside_source": False,
        "is_source_inside_target": False,

        "warnings": [],
        "is_acceptable": False,
    }

    if not src or not dst:
        result["warnings"].append("NO_PATH_PROVIDED")
        return result

    try:
        src_p = Path(src).resolve()
        dst_p = Path(dst).resolve()
    except Exception:
        result["warnings"].append("PATH_RESOLVE_FAILED")
        return result

    # ---------- Source checks ----------
    if not src_p.exists() or not src_p.is_dir():
        result["warnings"].append("INVALID_SOURCE_PATH")
        return result

    # ---------- Target existence / parent viability ----------
    if dst_p.exists():
        result["exists"] = True

        if not dst_p.is_dir():
            result["warnings"].append("TARGET_NOT_DIRECTORY")
            return result

        # Directory exists → we'll test writability later
        result["is_directory"] = True

    else:
        # Target does not exist: check parent
        parent = dst_p.parent

        if not parent.exists() or not parent.is_dir():
            result["warnings"].append("TARGET_PARENT_NOT_FOUND")
            return result

        # Check parent writability (can we create dst later?)
        if not os.access(parent, os.W_OK):
            result["warnings"].append("TARGET_PARENT_NOT_WRITABLE")
            return result

        # Valid case: target can be created later
        result["exists"] = False
        result["is_directory"] = True
        result["warnings"].append("TARGET_WILL_BE_CREATED")

    result["is_valid_path"] = True

    # ---------- Path relationship checks ----------
    if dst_p == src_p:
        result["is_same_as_source"] = True
        result["warnings"].append("TARGET_EQUALS_SOURCE")
        return result

    if _is_relative_to(dst_p, src_p):
        result["is_inside_source"] = True
        result["warnings"].append("TARGET_INSIDE_SOURCE")
        return result

    if _is_relative_to(src_p, dst_p):
        result["is_source_inside_target"] = True
        result["warnings"].append("SOURCE_INSIDE_TARGET")
        return result

    # Advisory only: inspection must not overwrite or remove a user file.
    test_dir = dst_p if dst_p.exists() else dst_p.parent
    if not os.access(test_dir, os.W_OK | os.X_OK):
        result["warnings"].append("TARGET_NOT_WRITABLE")
        return result
    result["is_writable"] = True

    # ---------- Emptiness check (warning only) ----------
    try:
        if dst_p.exists():
            entries = list(dst_p.iterdir())
            result["is_empty"] = len(entries) == 0
            if not result["is_empty"]:
                result["warnings"].append("TARGET_NOT_EMPTY")
        else:
            # Non-existing target is implicitly empty
            result["is_empty"] = True
    except Exception:
        result["warnings"].append("CANNOT_LIST_TARGET")
        return result

    # ---------- Final acceptability ----------
    result["is_acceptable"] = True
    return result

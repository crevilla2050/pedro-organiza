#!/usr/bin/env python3
"""
consolidate_music.py

High-level overview
-------------------
This module implements the "knowledge" layer of a music consolidation
pipeline. Its goal is to scan a source music tree, extract metadata and
content fingerprints, compute stable file identifiers (SHA-256), suggest a
canonical destination path in the user's music library, and stage the
resulting operations in a lightweight SQLite database.

The database acts as a staging area that separates *analysis* from
*execution* — the `files` table records discovered files and metadata,
the `album_art` table stores discovered artwork candidates, and the
`actions` table records explicit intents (for example: move this file
from A to B). This two-step design (analyze -> apply) gives users an
opportunity to review and modify proposed actions before they are
actually performed.

Main responsibilities in this file:
- Discover audio files under a source directory
- Extract tags/metadata using Mutagen
- Compute SHA-256 digests for exact de-duplication
- Optionally compute audio fingerprints (Chromaprint) for fuzzy
    duplicate detection
- Suggest a sanitized, canonical path inside the user library
- Persist metadata, signals and proposed actions into a SQLite DB

This file is intentionally written as a set of small, testable
functions (utility helpers, DB helpers, metadata ingestion and the
top-level `analyze_files`). Other parts of the project are expected to
consume the DB created/updated by this module.
"""

import os
import sqlite3
import hashlib
import subprocess
import re
import unicodedata
import logging
from datetime import datetime, timezone
from pathlib import Path

from mutagen import File as MutagenFile
from dotenv import load_dotenv
from backend.normalization import normalize_text
from backend.scan_finalize import finalize_scan
from backend.container_detection import detect_container_from_header

try:
    from tqdm import tqdm
except Exception:
    tqdm = None

try:
    import chromaprint
except Exception:
    chromaprint = None

# ================= I18N MESSAGE KEYS =================

MSG_DB_NOT_PROVIDED = "DB_NOT_PROVIDED"
MSG_LIB_NOT_PROVIDED = "LIB_NOT_PROVIDED"
MSG_FOUND_AUDIO_FILES = "FOUND_AUDIO_FILES"
MSG_ANALYSIS_COMPLETE = "ANALYSIS_COMPLETE"
MSG_SCHEMA_UPGRADE_ADD_COLUMN = "SCHEMA_UPGRADE_ADD_COLUMN"
MSG_LAUNCH_GENRE_NORMALIZATION = "LAUNCH_GENRE_NORMALIZATION"
MSG_GENRE_NORMALIZATION_FAILED = "GENRE_NORMALIZATION_FAILED"

# ================= CONFIG =================

SUPPORTED_EXTS = {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".aac", ".opus"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
COMMON_COVER_NAMES = {"cover", "folder", "front", "album", "albumart"}

ENABLE_CHROMAPRINT = True
FP_SECONDS = 90
DATABASES_DIR = Path("databases")


load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
)


# ================= ENV HELPERS =================

def _update_env(key, value):
    """
    Persist a single key=value pair into a local `.env` file.

    Behavior:
    - If `.env` exists, load existing lines and drop any previous
      occurrences of `key`.
    - Append the new `key=value` pair and write the file back.

    Note: this is a convenience helper to make CLI usage remember the
    chosen DB/library paths between runs. It is intentionally simple —
    not a replacement for a full configuration management solution.
    """

    lines = []
    if os.path.exists(".env"):
        with open(".env", "r") as f:
            lines = f.readlines()

    # Remove any existing line that sets this key, then append the
    # new one. Writing the whole file is simpler and avoids partial
    # update complexity.
    lines = [l for l in lines if not l.startswith(f"{key}=")]
    lines.append(f"{key}={value}\n")

    with open(".env", "w") as f:
        f.writelines(lines)


def resolve_env_path(key, cli_value=None):
    """Resolve a CLI or environment path without persisting it."""

    load_dotenv(override=False)

    if cli_value:
        return os.path.abspath(cli_value)

    value = os.getenv(key)
    if value:
        return os.path.abspath(value)

    # Raise a structured error so callers can map to localized
    # messages (see MSG_* constants above).
    raise RuntimeError({
        "key": MSG_DB_NOT_PROVIDED if key == "MUSIC_DB" else MSG_LIB_NOT_PROVIDED,
        "params": {"key": key}
    })


def resolve_database_path(cli_value=None):
    """
    Resolve the SQLite database path and ensure it lives inside the
    repository `databases/` folder when a relative path is provided.

    Behavior details:
    - Create the `databases/` directory if it does not exist.
    - Prefer `cli_value` over the `MUSIC_DB` environment variable.
    - If a relative path (parent == '.') is provided we place the
      DB file under `databases/` to keep runtime artifacts together.
    - Resolve the path without modifying environment configuration.
    """

    DATABASES_DIR.mkdir(exist_ok=True)
    load_dotenv(override=False)

    raw = cli_value or os.getenv("MUSIC_DB")
    if not raw:
        raise RuntimeError({
            "key": MSG_DB_NOT_PROVIDED,
            "params": {"key": "MUSIC_DB"}
        })

    p = Path(raw)
    # If user provided a bare filename, store it under the
    # `databases/` directory to avoid littering the working directory.
    if p.parent == Path("."):
        p = DATABASES_DIR / p

    p = p.resolve()
    return str(p)

# ================= UTILITIES =================

def log(msg):
    logging.info(msg)


def maybe_progress(it, desc=None, enable=False):
    """
    Wrap an iterator with `tqdm` progress UI only when requested and
    `tqdm` is available. This helper keeps callers free of UI
    conditional logic and makes progress optional (useful for tests
    and CI runs where a progress bar is undesirable).
    """

    if enable and tqdm:
        return tqdm(it, desc=desc)
    return it


def utcnow():
    return datetime.now(timezone.utc).isoformat()

# ============================================================
# MULTI-LIBRARY HELPERS (additive, backward compatible)
# ============================================================

def get_or_create_library(conn, root_path: str):
    """
    Register a source library if not already present.
    Deterministic: root_path is unique key.
    """
    root_path = str(Path(root_path).resolve())

    row = conn.execute(
        "SELECT id FROM libraries WHERE root_path=?",
        (root_path,),
    ).fetchone()

    if row:
        return row["id"]

    now = utcnow()
    cur = conn.execute(
        """
        INSERT INTO libraries (name, root_path, created_at)
        VALUES (?, ?, ?)
        """,
        (Path(root_path).name, root_path, now),
    )
    return cur.lastrowid


def link_file_to_library(conn, file_id: int, library_id: int):
    """
    Upsert mapping between file and library.
    """
    now = utcnow()

    conn.execute(
        """
        INSERT INTO file_library_map (file_id, library_id, first_seen, last_update)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(file_id, library_id)
        DO UPDATE SET last_update=excluded.last_update
        """,
        (file_id, library_id, now, now),
    )


def is_audio_file(p: Path):
    """Return True when `p` points to an audio file we can analyze.

    The function checks both that the path is a file and that the file
    extension is in the supported list. The extension check is used as
    a fast filter; Mutagen will do the final parsing during tag
    extraction.
    """

    return p.is_file() and p.suffix.lower() in SUPPORTED_EXTS


def sha256_file(path: Path):
    """Compute a streaming SHA-256 hex digest for `path`.

    Reading in 64KB chunks avoids allocating huge buffers for large
    files and keeps memory usage predictable.
    """

    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_str(s):
    """Normalize a text value by removing Unicode combining marks.

    This converts characters into NFKD form and strips diacritics so
    subsequent normalization and comparison steps are more stable.
    Returns an empty string when input is falsy.
    """

    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).strip()


def sanitize_for_fs(s):
    """Make a metadata string safe for use as a filename or directory.

    This helper:
    - Normalizes Unicode (removes combining marks)
    - Replaces characters invalid in filenames with underscore
    - Trims trailing spaces and dots (common filesystem nuisance)
    - Truncates to a conservative length (120 chars)

    If the input is falsy we return the literal "Unknown" so callers
    downstream can still build a path.
    """

    if not s:
        return "Unknown"
    s = normalize_str(s)
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s)
    return s.strip(" .")[:120]


def normalize_track(track_raw):
    """Normalize various `tracknumber` tag formats to a two-digit
    string like '01'.

    Typical tag values may be integers, strings like '1' or '1/12', or
    lists (depending on the tag library). This helper extracts the
    leading number and returns it zero-padded to two digits, or `None`
    when the value is not a pure digit.
    """

    if not track_raw:
        return None
    if isinstance(track_raw, list):
        track_raw = track_raw[0]
    track_raw = str(track_raw).strip()
    if "/" in track_raw:
        track_raw = track_raw.split("/", 1)[0]
    return f"{int(track_raw):02d}" if track_raw.isdigit() else None


def recommended_path_for(root, meta, ext):
    """Suggest a canonical filesystem path for a file given metadata.

    The strategy is straightforward: use `album_artist` (fall back to
    `artist`) and `album` as directory names, and a filename that
    optionally prefixes the title with a zero-padded track number.
    Filenames and directories are sanitized using `sanitize_for_fs` to
    minimise filesystem errors across platforms.
    """

    artist = sanitize_for_fs(meta.get("album_artist") or meta.get("artist") or "Unknown Artist")
    album = sanitize_for_fs(meta.get("album") or "Unknown Album")
    title = sanitize_for_fs(meta.get("title") or meta.get("orig_name"))
    track = meta.get("track")
    fname = f"{track} - {title}{ext}" if track else f"{title}{ext}"
    return str(Path(root) / artist / album / fname)


def hash_image_bytes(data: bytes) -> str:
    """Return SHA-256 hex digest for image bytes.

    Used to detect identical album art blobs coming from different
    sources (embedded artwork vs local cover files vs web-scraped
    images).
    """

    return hashlib.sha256(data).hexdigest()

# ================= DATABASE HELPERS =================

def ensure_column(c, table, column, ddl):
    """Require an existing column without altering the schema."""
    cols = {
        row[1]
        for row in c.execute(f"PRAGMA table_info({table})")
    }

    if column not in cols:
        raise RuntimeError(
            f"Required schema column missing: {table}.{column}"
        )


def ensure_export_columns(c):
    ensure_column(c, "files", "export_name_cache", "export_name_cache TEXT")

def ensure_normalized_columns(c):
    ensure_column(c, "files", "artist_norm", "artist_norm TEXT")
    ensure_column(c, "files", "album_artist_norm", "album_artist_norm TEXT")
    ensure_column(c, "files", "album_norm", "album_norm TEXT")
    ensure_column(c, "files", "title_norm", "title_norm TEXT")

def ensure_metadata_columns(c):
    """
    Ensure all optional metadata columns exist.

    This function is additive and idempotent.
    It allows forward-compatible schema upgrades without forcing
    users to rebuild their database.
    """

    ensure_column(c, "files", "composer", "composer TEXT")
    ensure_column(c, "files", "year", "year TEXT")
    ensure_column(c, "files", "bpm", "bpm INTEGER")
    ensure_column(c, "files", "disc", "disc TEXT")
    ensure_column(c, "files", "track_total", "track_total TEXT")
    ensure_column(c, "files", "disc_total", "disc_total TEXT")
    ensure_column(c, "files", "comment", "comment TEXT")
    ensure_column(c, "files", "lyrics", "lyrics TEXT")
    ensure_column(c, "files", "publisher", "publisher TEXT")
    ensure_column(c, "files", "quarantined_path","quarantined_path TEXT")
    ensure_column(c, "files", "quarantined_at","quarantined_at TEXT")
    ensure_column(c, "files", "delete_mode","delete_mode TEXT DEFAULT 'quarantine'")


def ensure_alias_views(c):
    """Delegate alias schema assertions to the shared implementation."""
    from backend.db_views import ensure_alias_views as require_views

    require_views(c)


def ensure_mark_delete_column(c):
    ensure_column(c, "files", "mark_delete", "mark_delete INTEGER DEFAULT 0")


def ensure_genres_columns(c):
    """
    Ensure optional / forward-compatible columns on `genres`.
    """
    ensure_column(
        c,
        "genres",
        "active",
        "active INTEGER DEFAULT 1"
    )

def ensure_export_tables(c):
    """Require the authoritative export tables."""
    tables = {
        row[0]
        for row in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }

    missing = {"export_runs", "export_files"} - tables

    if missing:
        raise RuntimeError(
            f"Required export tables missing: {sorted(missing)}"
        )


def normalize_file_row(c, file_id):
    """Compute and persist normalized textual fields for a file.

    The `normalize_text` function (imported from `normalization`) is
    the project's canonical normalizer for comparing artists,
    albums and titles. Normalized fields are used by the database
    views in `ensure_alias_views` to detect likely duplicates where
    tags differ by punctuation, case or similar noise.
    """

    row = c.execute(
        """
        SELECT artist, album_artist, album, title
        FROM files
        WHERE id = ?
        """,
        (file_id,),
    ).fetchone()

    if not row:
        return

    c.execute(
        """
        UPDATE files
        SET
            artist_norm = ?,
            album_artist_norm = ?,
            album_norm = ?,
            title_norm = ?
        WHERE id = ?
        """,
        (
            normalize_text(row["artist"]),
            normalize_text(row["album_artist"]),
            normalize_text(row["album"]),
            normalize_text(row["title"]),
            file_id,
        ),
    )


# ================= DATABASE =================

def create_db(db_path):
    """Initialize an empty database or validate an existing one."""

    from backend.db_schema import (
        initialize_schema,
        validate_schema,
    )

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA foreign_keys = ON")

        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("Could not enable foreign keys")

        existing = conn.execute("""
            SELECT name
            FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%'
            AND type IN ('table', 'view', 'index', 'trigger')
            LIMIT 1
        """).fetchone()

        if existing is None:
            initialize_schema(conn)
        else:
            validate_schema(conn)

        return conn

    except BaseException:
        conn.close()
        raise

# ================= FINGERPRINT =================

def compute_fingerprint(path: Path, *, snapshot_fd=None):
    """Compute an audio fingerprint using Chromaprint/ffmpeg.

    Steps:
    1. Use `ffmpeg` to render the first `FP_SECONDS` seconds of audio to
       a raw PCM stream (`s16le`, mono, 44.1kHz).
    2. Feed the raw PCM to Chromaprint's fingerprinter and obtain a
       fingerprint string.
    3. Hash the fingerprint with SHA-1 to keep stored values concise
       and consistent.

    The function is defensive: when missing dependencies (`chromaprint`
    package or `ENABLE_CHROMAPRINT` disabled) or when `ffmpeg` fails
    the function returns `None` so the rest of the pipeline can still
    proceed using other signals (like SHA-256).
    """

    if not ENABLE_CHROMAPRINT or chromaprint is None:
        return None

    try:
        cmd = [
            "ffmpeg", "-v", "quiet",
            "-t", str(FP_SECONDS),
            "-i", str(path),
            "-f", "s16le",
            "-ac", "1",
            "-ar", "44100",
            "-"
        ]

        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **({} if snapshot_fd is None else {"pass_fds": (snapshot_fd,)}),
            check=True
        )

        if not proc.stdout:
            return None

        fp = chromaprint.Fingerprinter(44100, 1)
        fp.feed(proc.stdout)
        fingerprint, _ = fp.finish()

        # Store a short, stable representation by hashing the
        # fingerprint payload. SHA-1 is used here because we don't need
        # cryptographic strength — only a compact, stable id.
        return hashlib.sha1(fingerprint.encode()).hexdigest()

    except Exception:
        # Fingerprint computation is best-effort; failures shouldn't
        # abort the entire analysis pipeline.
        return None
    
# ================= METADATA =================

def extract_tags(path: Path):
    """Extract tags and technical info from an audio file using Mutagen."""
    try:
        audio = MutagenFile(path, easy=True)
        raw = MutagenFile(path, easy=False)

        album_artist = audio.get("albumartist", [None])[0] if audio else None
        is_comp = 0

        if raw and hasattr(raw, "tags"):
            for k in raw.tags.keys():
                if str(k).lower() in ("tcmp", "compilation", "cpil"):
                    is_comp = 1
                    break

        track_raw = audio.get("tracknumber", [None])[0] if audio else None
        track = normalize_track(track_raw)
        track_total = None
        if track_raw and "/" in str(track_raw):
            parts = str(track_raw).split("/", 1)
            if len(parts) == 2:
                track_total = parts[1]

        disc_raw = audio.get("discnumber", [None])[0] if audio else None
        disc = disc_raw.split("/")[0] if disc_raw and "/" in str(disc_raw) else disc_raw
        disc_total = None
        if disc_raw and "/" in str(disc_raw):
            parts = str(disc_raw).split("/", 1)
            if len(parts) == 2:
                disc_total = parts[1]

        return {
            "artist": audio.get("artist", [None])[0] if audio else None,
            "album_artist": album_artist,
            "album": audio.get("album", [None])[0] if audio else None,
            "title": audio.get("title", [None])[0] if audio else None,

            "track": track,
            "track_total": track_total,
            "disc": disc,
            "disc_total": disc_total,

            # ---------- NEW METADATA ----------
            "composer": audio.get("composer", [None])[0] if audio else None,
            "year": audio.get("date", [None])[0] if audio else None,
            "bpm": (
                int(audio.get("bpm", [None])[0])
                if audio and audio.get("bpm", [None])[0]
                and str(audio.get("bpm", [None])[0]).isdigit()
                else None
            ),
            "comment": audio.get("comment", [None])[0] if audio else None,
            "lyrics": None,
            "publisher": audio.get("publisher", [None])[0] if audio else None,
            # ----------------------------------

            "genre": audio.get("genre", [None])[0] if audio else None,
            "duration": getattr(audio.info, "length", None) if audio else None,
            "bitrate": getattr(audio.info, "bitrate", None) if audio else None,
            "is_compilation": is_comp,
            "orig_name": path.stem,
        }

    except Exception:
        return {
            "artist": None,
            "album_artist": None,
            "album": None,
            "title": None,

            "track": None,
            "track_total": None,
            "disc": None,
            "disc_total": None,

            "composer": None,
            "year": None,
            "bpm": None,
            "comment": None,
            "lyrics": None,
            "publisher": None,

            "genre": None,
            "duration": None,
            "bitrate": None,
            "is_compilation": 0,
            "orig_name": path.stem,
        }

# ================= INGEST =================

def analyze_files(
    src,
    lib,
    db_path,
    progress=False,
    with_fingerprint=False,
    search_covers=False,
    only_states=None,
    exclude_states=None,
    db_mode="full",
    no_overwrite=False,
    lifecycle_state="ANALYZED",
    create_actions=True,
    precommit_check=None,
    approved_files=None,
    file_check=None,
    reviewed_rows=None,
    prepare_receipt=None,
):
    from backend.reserved_paths import is_reserved
    if src and is_reserved(src):
        raise RuntimeError("RESERVED_LIBRARY_PATH")
    ALLOWED_DB_MODES = {"full", "schema-only", "db-update-only", "normalize-only"}

    if db_mode not in ALLOWED_DB_MODES:
        raise RuntimeError(f"Invalid db_mode: {db_mode}")

    from backend.lock_service import acquire_lock, release_lock

    lock = acquire_lock("apply")
    try:
        from backend.scan_receipt import require_clear
        require_clear()
        conn = create_db(db_path)
        try:
            c = conn.cursor()

            # Ensure detected_container column exists (late additive schema)
            from backend.db_schema_helpers import ensure_column
            # Only ensure column if files table exists
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if "files" in tables:
                ensure_column(c, "files", "detected_container", "detected_container TEXT")

            # ---------------- MULTI-LIBRARY ----------------
            library_id = None
            if src:
                library_id = get_or_create_library(conn, src)

            now = utcnow()
            scan_started_at = now

            # Persist environment roots
            if db_mode in ("full", "schema-only", "db-update-only"):
                c.execute("""
                    UPDATE pedro_environment
                    SET
                        source_root = COALESCE(?, source_root),
                        library_root = COALESCE(?, library_root),
                        last_update = ?
                    WHERE id = 1
                """, (
                    os.path.abspath(src) if src else None,
                    os.path.abspath(lib) if lib else None,
                    now,
                ))

            # Schema-only mode
            if db_mode == "schema-only":
                log("Schema migration only — no file scanning")
                conn.commit()
                return

            if not src:
                raise RuntimeError("src must be provided for db_mode = " + db_mode)

            from backend.reserved_paths import walk_library
            audio_list = ([p for p in walk_library(src) if is_audio_file(p)]
                          if approved_files is None else list(approved_files))
            log({"key": MSG_FOUND_AUDIO_FILES, "params": {"count": len(audio_list)}})

            for p in maybe_progress(audio_list, "Analyzing", progress):
                if reviewed_rows is not None:
                    from backend.reviewed_track import reviewed_track
                    reviewed = reviewed_rows[str(p)]
                    with reviewed_track(p, reviewed) as (snapshot, fd):
                        sha = sha256_file(snapshot)
                        if sha != reviewed['sha256']:
                            raise ValueError('SOURCE_CHANGED_DURING_SCAN')
                        meta = extract_tags(snapshot)
                        meta["orig_name"] = p.stem
                        fp = compute_fingerprint(snapshot, snapshot_fd=fd) if with_fingerprint else None
                        detected_container = detect_container_from_header(str(snapshot))
                        size = reviewed['size']
                else:
                    meta = extract_tags(p)
                    sha = sha256_file(p) if db_mode != "db-update-only" else None
                    fp = compute_fingerprint(p) if (with_fingerprint and db_mode == "full") else None
                    detected_container = detect_container_from_header(str(p))
                    size = p.stat().st_size
                if file_check is not None:
                    file_check(p, sha)
                rec = recommended_path_for(lib, meta, p.suffix) if db_mode == "full" else None
                now = utcnow()

                row = c.execute(
                    "SELECT id, lifecycle_state FROM files WHERE original_path=? AND bool_exists=1",
                    (str(p),)
                ).fetchone()

                if row:
                    is_new = False
                else:
                    is_new = True

                sql = """ INSERT INTO files (
                    original_path, sha256, size_bytes,
                    artist, album_artist, album, title,
                    track, track_total,
                    disc, disc_total,
                    genre, composer, year, bpm, comment, lyrics, publisher,
                    duration, bitrate, fingerprint,
                    is_compilation, recommended_path,
                    lifecycle_state,
                    first_seen, last_update,
                    notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(original_path) WHERE bool_exists=1 DO UPDATE SET
                sha256 = COALESCE(excluded.sha256, sha256),
                size_bytes = COALESCE(excluded.size_bytes, size_bytes),
                last_update = excluded.last_update
                """

                insert_values = (
                    str(p),
                    sha,
                    size,
                    meta["artist"],
                    meta["album_artist"],
                    meta["album"],
                    meta["title"],
                    meta["track"],
                    meta["track_total"],
                    meta["disc"],
                    meta["disc_total"],
                    meta.get("genre"),
                    meta.get("composer"),
                    meta.get("year"),
                    meta.get("bpm"),
                    meta.get("comment"),
                    meta.get("lyrics"),
                    meta.get("publisher"),
                    meta["duration"],
                    meta["bitrate"],
                    fp,
                    meta["is_compilation"],
                    rec,
                    lifecycle_state,
                    now,
                    now,
                    None,
                )

                c.execute(sql, insert_values)

                file_id = c.execute(
                    "SELECT id FROM files WHERE original_path=? AND bool_exists=1",
                    (str(p),)
                ).fetchone()[0]

                # ---------------- STORE DETECTED CONTAINER ----------------
                if detected_container and detected_container != "":
                    c.execute("""
                        UPDATE files
                        SET detected_container = COALESCE(detected_container, ?)
                        WHERE id = ?
                    """, (detected_container, file_id))

                # ---------------- MULTI-LIBRARY LINK ----------------
                if library_id:
                    link_file_to_library(conn, file_id, library_id)

                # Normalize
                normalize_file_row(c, file_id)

                # Create move actions
                if is_new and db_mode == "full" and create_actions:
                    c.execute("""
                        INSERT INTO actions (
                            file_id, action, src_path, dst_path, created_at
                        )
                        VALUES (?, 'move', ?, ?, ?)
                    """, (file_id, str(p), rec, now))

                # Album art placeholder
                if search_covers and db_mode == "full":
                    file_row = c.execute("""
                        SELECT album_artist, album, is_compilation
                        FROM files WHERE id=?
                    """, (file_id,)).fetchone()
                    # ingest_album_art_for_file(...)

            if precommit_check is not None:
                precommit_check()

            # ---------------- FINALIZE SCAN ----------------
            if library_id:
                finalize_scan(conn, library_id, scan_started_at)

            if db_mode == "full":
                from uuid import uuid4
                scan_uuid = str(uuid4())
                if not conn.in_transaction:
                    raise RuntimeError("Missing ingestion transaction")
                if prepare_receipt is not None:
                    prepare_receipt(conn, scan_uuid)
                if c.execute("UPDATE pedro_environment SET last_scan_uuid=? WHERE id=1",
                             (scan_uuid,)).rowcount != 1:
                    raise RuntimeError("Missing catalog singleton")
            conn.commit()
            log(MSG_ANALYSIS_COMPLETE)
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
    finally:
        release_lock(lock)

# ================= CLI =================

def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--src")
    parser.add_argument("--lib")
    parser.add_argument("--db")
    parser.add_argument("--progress", action="store_true")
    parser.add_argument("--with-fingerprint", action="store_true")
    parser.add_argument("--search-covers", action="store_true")
    parser.add_argument("--edit-tags", action="store_true")
    parser.add_argument("--only-state")
    parser.add_argument("--exclude-state")
    parser.add_argument(
        "--db-mode",
        choices=["full", "schema-only", "db-update-only", "normalize-only"],
        default="full",
        help="Control how Pedro updates the database"
    )
    parser.add_argument("--no-overwrite", action="store_true")

    args = parser.parse_args()

    # Enforce --src only when mode requires scanning
    if args.db_mode not in ("schema-only", "normalize-only") and not args.src:
        parser.error("--src is required unless --db-mode is schema-only or normalize-only")

    analyze_files(
        src=args.src,
        lib=args.lib,
        db_path=args.db,
        progress=args.progress,
        with_fingerprint=args.with_fingerprint,
        search_covers=args.search_covers,
        db_mode=args.db_mode,
        no_overwrite=args.no_overwrite,
    )

if __name__ == "__main__":
    main()

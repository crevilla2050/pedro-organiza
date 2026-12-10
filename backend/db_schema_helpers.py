"""
Pedro Organiza — Schema helper utilities

These are idempotent helpers used by migrations and bootstrapping.
No runtime logic allowed here.
"""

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



# --------------------------------------------------
# FILES TABLE EXTENSIONS
# --------------------------------------------------

def ensure_metadata_columns(c):
    ensure_column(c, "files", "composer", "composer TEXT")
    ensure_column(c, "files", "year", "year TEXT")
    ensure_column(c, "files", "bpm", "bpm INTEGER")
    ensure_column(c, "files", "disc", "disc TEXT")
    ensure_column(c, "files", "track_total", "track_total TEXT")
    ensure_column(c, "files", "disc_total", "disc_total TEXT")
    ensure_column(c, "files", "comment", "comment TEXT")
    ensure_column(c, "files", "lyrics", "lyrics TEXT")
    ensure_column(c, "files", "publisher", "publisher TEXT")
    ensure_column(c, "files", "quarantined_path", "quarantined_path TEXT")
    ensure_column(c, "files", "quarantined_at", "quarantined_at TEXT")
    ensure_column(c, "files", "delete_mode", "delete_mode TEXT DEFAULT 'quarantine'")


def ensure_normalized_columns(c):
    ensure_column(c, "files", "artist_norm", "artist_norm TEXT")
    ensure_column(c, "files", "album_artist_norm", "album_artist_norm TEXT")
    ensure_column(c, "files", "album_norm", "album_norm TEXT")
    ensure_column(c, "files", "title_norm", "title_norm TEXT")


def ensure_export_columns(c):
    ensure_column(c, "files", "export_name_cache", "export_name_cache TEXT")


def ensure_mark_delete_column(c):
    ensure_column(c, "files", "mark_delete", "mark_delete INTEGER DEFAULT 0")


# --------------------------------------------------
# GENRES
# --------------------------------------------------

def ensure_genres_columns(c):
    ensure_column(c, "genres", "active", "active INTEGER DEFAULT 1")


# --------------------------------------------------
# EXPORT ENGINE
# --------------------------------------------------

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


def ensure_container_column(c):
    # Only ensure column if files table exists
    tables = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    if "files" in tables:
        ensure_column(c, "files", "detected_container", "detected_container TEXT")
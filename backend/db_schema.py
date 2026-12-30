"""Pedro Organiza — Authoritative schema v10."""

from uuid import UUID, uuid4

SCHEMA_VERSION = 10

EXECUTION_JOURNAL_SQL = """CREATE TABLE execution_journal (
        id INTEGER PRIMARY KEY, plan_hash TEXT NOT NULL, action_id INTEGER NOT NULL,
        operation TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
        ('intent', 'success', 'failure', 'unresolved')),
        source TEXT NOT NULL, destination TEXT, source_precondition TEXT NOT NULL,
        updated_at TEXT NOT NULL, details TEXT
    );"""


SCHEMA_V8_SQL = """
CREATE TABLE IF NOT EXISTS files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        original_path TEXT,
        bool_exists INTEGER NOT NULL DEFAULT 1
            CHECK (bool_exists IN (0, 1)),
        sha256 TEXT,
        size_bytes INTEGER,
        detected_container TEXT,
        artist TEXT,
        album_artist TEXT,
        album TEXT,
        title TEXT,
        track TEXT,
        genre TEXT,
        duration REAL,
        bitrate INTEGER,
        fingerprint TEXT,
        is_compilation INTEGER DEFAULT 0,
        recommended_path TEXT,
        lifecycle_state TEXT DEFAULT 'new',
        first_seen TEXT,
        last_update TEXT,
        notes TEXT,
        mark_delete INTEGER DEFAULT 0,
        quarantined_path TEXT,
        quarantined_at TEXT,
        delete_mode TEXT DEFAULT 'quarantine',
        composer TEXT,
        year TEXT,
        bpm INTEGER,
        disc TEXT,
        track_total TEXT,
        disc_total TEXT,
        comment TEXT,
        lyrics TEXT,
        publisher TEXT,
        artist_norm TEXT,
        album_artist_norm TEXT,
        album_norm TEXT,
        title_norm TEXT,
        export_name_cache TEXT,
        presence_state TEXT DEFAULT 'present',
        last_seen TEXT
    );

    CREATE TABLE IF NOT EXISTS export_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        preset_name TEXT NOT NULL,
        preset_hash TEXT NOT NULL,
        target_root TEXT NOT NULL,
        file_count INTEGER NOT NULL,
        total_bytes INTEGER NOT NULL,
        deterministic_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        dry_run INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS export_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        export_run_id INTEGER NOT NULL,
        file_id INTEGER NOT NULL,
        src_path TEXT NOT NULL,
        dst_path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        status TEXT DEFAULT 'planned',
        FOREIGN KEY(export_run_id) REFERENCES export_runs(id),
        FOREIGN KEY(file_id) REFERENCES files(id)
    );

    CREATE TABLE IF NOT EXISTS album_art (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        album_artist TEXT,
        album TEXT,
        is_compilation INTEGER DEFAULT 0,
        image_hash TEXT,
        source TEXT,
        confidence REAL,
        mime TEXT,
        width INTEGER,
        height INTEGER,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        file_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        src_path TEXT NOT NULL,
        dst_path TEXT,
        status TEXT DEFAULT 'pending',
        error TEXT,
        created_at TEXT NOT NULL,
        applied_at TEXT,
        FOREIGN KEY(file_id) REFERENCES files(id)
    );

    CREATE TABLE IF NOT EXISTS genres (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        normalized_name TEXT NOT NULL UNIQUE,
        source TEXT DEFAULT 'user',
        created_at TEXT NOT NULL,
        active INTEGER DEFAULT 1,
        updated_at TEXT
    );

    CREATE TABLE IF NOT EXISTS genre_mappings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        raw_token TEXT NOT NULL,
        normalized_token TEXT NOT NULL UNIQUE,
        genre_id INTEGER,
        source TEXT DEFAULT 'user',
        created_at TEXT NOT NULL,
        FOREIGN KEY (genre_id) REFERENCES genres(id)
    );

    CREATE TABLE IF NOT EXISTS file_genres (
        file_id INTEGER NOT NULL,
        genre_id INTEGER NOT NULL,
        source TEXT DEFAULT 'tag',
        confidence REAL DEFAULT 1.0,
        created_at TEXT NOT NULL,
        PRIMARY KEY (file_id, genre_id),
        FOREIGN KEY (file_id) REFERENCES files(id),
        FOREIGN KEY (genre_id) REFERENCES genres(id)
    );
                    
    CREATE TABLE IF NOT EXISTS pedro_environment (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        database_id TEXT NOT NULL,
        source_root TEXT,
        library_root TEXT,
        schema_version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        last_update TEXT NOT NULL
    );
                    
    CREATE TABLE IF NOT EXISTS tags (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        color TEXT,
        created_at TEXT NOT NULL
    );

    


    CREATE INDEX IF NOT EXISTS idx_genres_norm ON genres(normalized_name);
    CREATE INDEX IF NOT EXISTS idx_file_genres_file ON file_genres(file_id);
    CREATE INDEX IF NOT EXISTS idx_file_genres_genre ON file_genres(genre_id);
    CREATE INDEX IF NOT EXISTS idx_genre_mappings_norm ON genre_mappings(normalized_token);
    CREATE INDEX IF NOT EXISTS idx_genres_active ON genres(active);
    CREATE INDEX IF NOT EXISTS idx_files_lifecycle ON files(lifecycle_state);
    CREATE INDEX IF NOT EXISTS idx_files_size ON files(size_bytes);
    CREATE INDEX IF NOT EXISTS idx_export_runs_hash ON export_runs(deterministic_hash);
    CREATE INDEX IF NOT EXISTS idx_export_files_run ON export_files(export_run_id);
    CREATE INDEX IF NOT EXISTS idx_export_files_file ON export_files(file_id);

CREATE UNIQUE INDEX idx_files_existing_path
        ON files(original_path)
        WHERE bool_exists = 1;

CREATE TABLE playlists (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        description TEXT,
        created_at TEXT NOT NULL,
        last_update TEXT NOT NULL
    );

CREATE TABLE playlist_tracks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        playlist_id INTEGER NOT NULL,
        file_id INTEGER NOT NULL,
        position INTEGER NOT NULL CHECK (position >= 1),
        UNIQUE (playlist_id, position),
        FOREIGN KEY (playlist_id)
            REFERENCES playlists(id) ON DELETE CASCADE,
        FOREIGN KEY (file_id)
            REFERENCES files(id) ON DELETE RESTRICT
    );

CREATE INDEX idx_playlist_tracks_file
        ON playlist_tracks(file_id);

CREATE TABLE IF NOT EXISTS libraries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        root_path TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS file_library_map (
        file_id INTEGER NOT NULL,
        library_id INTEGER NOT NULL,
        first_seen TEXT NOT NULL,
        last_update TEXT NOT NULL,
        drifted INTEGER DEFAULT 0,
        drifted_at TEXT,
        PRIMARY KEY (file_id, library_id),
        FOREIGN KEY (file_id) REFERENCES files(id),
        FOREIGN KEY (library_id) REFERENCES libraries(id)
    );

    CREATE INDEX IF NOT EXISTS idx_file_library_file
        ON file_library_map(file_id);

    CREATE INDEX IF NOT EXISTS idx_file_library_lib
        ON file_library_map(library_id);

CREATE TABLE IF NOT EXISTS filter_presets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT,
            filters_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

""" + EXECUTION_JOURNAL_SQL + """

CREATE TABLE IF NOT EXISTS tag_assignments (
            tag_id INTEGER NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (tag_id, entity_type, entity_id),
            FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
        );

CREATE VIEW IF NOT EXISTS alias_pairs_sha256 AS
        SELECT
            f1.id AS file_id,
            f2.id AS other_file_id,
            'sha256' AS signal_type,
            1.0 AS strength
        FROM files f1
        JOIN files f2
          ON f1.sha256 = f2.sha256
         AND f1.id < f2.id
        WHERE f1.sha256 IS NOT NULL;

CREATE VIEW IF NOT EXISTS alias_pairs_fingerprint AS
        SELECT
            f1.id AS file_id,
            f2.id AS other_file_id,
            'fingerprint' AS signal_type,
            0.9 AS strength
        FROM files f1
        JOIN files f2
          ON f1.fingerprint = f2.fingerprint
         AND f1.id < f2.id
        WHERE f1.fingerprint IS NOT NULL;

CREATE VIEW IF NOT EXISTS alias_pairs_artist_title AS
        SELECT
            f1.id AS file_id,
            f2.id AS other_file_id,
            'artist_title' AS signal_type,
            0.6 AS strength
        FROM files f1
        JOIN files f2
          ON f1.artist_norm = f2.artist_norm
         AND f1.title_norm = f2.title_norm
         AND f1.id < f2.id
        WHERE f1.artist_norm != ''
          AND f1.title_norm != '';

CREATE VIEW IF NOT EXISTS alias_pairs_album_title AS
        SELECT
            f1.id AS file_id,
            f2.id AS other_file_id,
            'album_title' AS signal_type,
            0.4 AS strength
        FROM files f1
        JOIN files f2
          ON f1.album_norm = f2.album_norm
         AND f1.title_norm = f2.title_norm
         AND f1.id < f2.id
        WHERE f1.album_norm != ''
          AND f1.title_norm != '';

CREATE VIEW IF NOT EXISTS alias_pairs_all AS
        SELECT * FROM alias_pairs_sha256
        UNION ALL
        SELECT * FROM alias_pairs_fingerprint
        UNION ALL
        SELECT * FROM alias_pairs_artist_title
        UNION ALL
        SELECT * FROM alias_pairs_album_title;

CREATE VIEW IF NOT EXISTS alias_pair_confidence AS
        SELECT
            file_id,
            other_file_id,
            COUNT(*) AS signal_count,
            SUM(strength) AS confidence_score
        FROM alias_pairs_all
        GROUP BY file_id, other_file_id;

CREATE VIEW IF NOT EXISTS alias_strong_edges AS
        SELECT
            file_id,
            other_file_id,
            signal_count,
            confidence_score
        FROM alias_pair_confidence
        WHERE signal_count >= 2
           OR confidence_score >= 1.5;

CREATE VIEW IF NOT EXISTS alias_edges_with_signals AS
        SELECT
            p.file_id,
            p.other_file_id,
            p.signal_type,
            p.strength
        FROM alias_pairs_all p
        JOIN alias_strong_edges s
          ON (
               (p.file_id = s.file_id AND p.other_file_id = s.other_file_id)
            OR (p.file_id = s.other_file_id AND p.other_file_id = s.file_id)
          );

CREATE TABLE migration_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_version INTEGER NOT NULL,
    to_version INTEGER NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE INDEX idx_actions_file
    ON actions(file_id);

CREATE INDEX idx_actions_status
    ON actions(status);

CREATE INDEX idx_genre_mappings_genre
    ON genre_mappings(genre_id);
"""
ADD_RECEIPT_SQL = "ALTER TABLE pedro_environment ADD COLUMN last_scan_uuid TEXT"
SCHEMA_V9_SQL = SCHEMA_V8_SQL + ADD_RECEIPT_SQL + ";\n"
ORGANIZATION_RUNS_SQL = """CREATE TABLE organization_runs (
  run_uuid TEXT PRIMARY KEY NOT NULL,
  database_id TEXT NOT NULL,
  scan_uuid TEXT NOT NULL UNIQUE,
  proposal_profile TEXT NOT NULL,
  proposal_sha256 TEXT NOT NULL,
  before_dex_identity TEXT NOT NULL
);"""
ORGANIZATION_OPERATIONS_SQL = """CREATE TABLE organization_operations (
  operation_uuid TEXT PRIMARY KEY NOT NULL,
  run_uuid TEXT NOT NULL REFERENCES organization_runs(run_uuid) ON DELETE RESTRICT,
  ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
  action_id INTEGER NOT NULL UNIQUE REFERENCES actions(id) ON DELETE RESTRICT,
  UNIQUE(run_uuid, ordinal)
);"""
SCHEMA_SQL = SCHEMA_V9_SQL + ORGANIZATION_RUNS_SQL + "\n" + ORGANIZATION_OPERATIONS_SQL + "\n"


def initialize_schema(conn):
    _initialize_schema(conn, SCHEMA_VERSION)


def _initialize_schema(conn, version):
    """
    Initialize a new or empty Pedro database.

    Existing schemas are never modified by this function.
    """
    from datetime import datetime, timezone

    if conn.in_transaction:
        raise RuntimeError(
            "Schema initialization requires a clean transaction"
        )

    conn.execute("PRAGMA foreign_keys = ON")

    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("Could not enable foreign keys")

    try:
        conn.execute("BEGIN IMMEDIATE")

        existing = conn.execute("""
            SELECT name
            FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%'
            AND type IN ('table', 'view', 'index', 'trigger')
        """).fetchall()

        if existing:
            raise RuntimeError(
                "Database is not empty; initialization refused"
            )

        # Execute individual SQL statements without executescript(),
        # which could implicitly commit the active transaction.
        statement = ""

        import sqlite3

        sql = {8: SCHEMA_V8_SQL, 9: SCHEMA_V9_SQL, 10: SCHEMA_SQL}[version]
        for line in sql.splitlines(keepends=True):
            statement += line

            if sqlite3.complete_statement(statement):
                conn.execute(statement)
                statement = ""

        if statement.strip():
            raise RuntimeError("Incomplete schema SQL statement")

        now = datetime.now(timezone.utc).isoformat()

        conn.execute("""
            INSERT INTO pedro_environment (
                id,
                database_id,
                schema_version,
                created_at,
                last_update
            )
            VALUES (1, ?, ?, ?, ?)
        """, (str(uuid4()), version, now, now))

        if conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0] != "ok":
            raise RuntimeError("Database integrity check failed")

        if conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchall():
            raise RuntimeError("Foreign key integrity check failed")

        conn.commit()

    except BaseException:
        conn.rollback()
        raise

def schema_signature(conn):
    """Return the deterministic structural signature of a database."""

    return tuple(
        tuple(row)
        for row in conn.execute("""
            SELECT type, name, tbl_name, sql
            FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%'
            ORDER BY type, name
        """)
    )


def validate_database_id(value):
    """Validate a canonical Pedro database UUID v4."""

    if not isinstance(value, str):
        raise ValueError("Invalid database UUID")

    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ValueError("Invalid database UUID") from exc

    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("Invalid database UUID")

    return value


def validate_schema(conn):
    return _validate_schema(conn, SCHEMA_VERSION)


def _validate_schema(conn, required):
    """
    Validate an existing Pedro database against the authoritative schema.

    Never modify or repair the supplied database.
    """
    import sqlite3

    try:
        rows = conn.execute("""
            SELECT id, schema_version, database_id
            FROM pedro_environment
        """).fetchall()

    except sqlite3.Error as exc:
        raise RuntimeError(
            "Not a valid Pedro database"
        ) from exc

    if len(rows) != 1 or rows[0][0] != 1:
        raise RuntimeError(
            "Invalid Pedro environment singleton"
        )

    version = rows[0][1]

    if version != required:
        raise RuntimeError(
            f"Unsupported schema version: {version}. "
            f"Expected: {required}"
        )

    try:
        validate_database_id(rows[0][2])
    except ValueError as exc:
        raise RuntimeError(
            "Invalid Pedro database identity"
        ) from exc

    reference = sqlite3.connect(":memory:")

    try:
        _initialize_schema(reference, required)

        expected = schema_signature(reference)
        actual = schema_signature(conn)

        if actual != expected:
            raise RuntimeError(
                "Database schema differs from "
                "the authoritative Pedro schema"
            )

    finally:
        reference.close()

    if required in (9, 10):
        receipt = conn.execute("SELECT last_scan_uuid FROM pedro_environment").fetchone()[0]
        if receipt is not None:
            try:
                validate_database_id(receipt)
            except ValueError as exc:
                raise RuntimeError("Invalid scan UUID") from exc
    return version

#!/usr/bin/env python3
"""
backend/execute_actions.py

Execution engine (Layer 3 – Hands)

This module applies filesystem actions that were previously planned and
recorded in the application's SQLite database. Actions are read from the
`files` table and applied deterministically: moves, archives, soft-deletes
(move to a trash folder), and user-requested skips (lock the file). The
module deliberately avoids re-analyzing tags or making destination
guesses — it treats the database as the single source of truth for what
should happen.

Behaviour notes:
- Actions are applied one-by-one and the database is updated immediately
    to reflect lifecycle changes (`applied`, `locked`, `error`).
- Optional album-art normalization runs after move/archive operations if
    `--normalize-art` is supplied and the `resize_images.normalize_image`
    function is available.
- All user-facing strings are loaded from i18n JSON files; keys are used
    throughout the code so the runtime is language-independent.
"""

import sqlite3
import argparse
import shutil
from pathlib import Path
from datetime import datetime, timezone
import os
import json
import hmac
from dotenv import load_dotenv

from backend.config_service import ensure_quarantine_exists


# Optional album art normalization
try:
    from backend.resize_images import normalize_image
except Exception:
    normalize_image = None


# ================= CONFIG =================

load_dotenv()

DB_PATH = os.getenv("MUSIC_DB")

I18N_LANG = os.getenv("PEDRO_LANG", "en")
I18N_PATH = Path("music-ui/src/i18n") / f"{I18N_LANG}.json"


# ================= I18N =================

def load_messages():
    if I18N_PATH.exists():
        try:
            with open(I18N_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

_MESSAGES = load_messages()

def msg(key: str) -> str:
    return _MESSAGES.get(key, key)


# ================= UTILITIES =================

def utcnow():
    """Return current UTC time as an ISO-8601 string for timestamps.

    Used to mark `last_update`, `applied_at`, and `created_at` fields in
    the database so the operation is auditable.
    """
    return datetime.now(timezone.utc).isoformat()

def log(key, **kwargs):
    """Localized timestamped logging helper.

    `key` is an i18n message key; `kwargs` are formatting parameters for
    the message. Failures during formatting are swallowed to avoid
    interrupting execution.
    """
    text = msg(key)
    if kwargs:
        try:
            text = text.format(**kwargs)
        except Exception:
            pass
    print(f"[{utcnow()}] {text}")

def connect_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def validate_execution_schema(conn):
    """Reject databases lacking the infrastructure required for execution.

    This is a read-only structural check, not a migration or a guarantee
    that execution is safe. The executor remains disabled until journaling
    and reconciliation are implemented and verified.
    """
    required = {
        "files": {"id", "original_path", "lifecycle_state", "last_update"},
        "actions": {"id", "file_id", "action", "src_path", "dst_path", "status", "error", "applied_at"},
        "execution_journal": {"id", "plan_hash", "action_id", "operation", "state", "source", "destination", "source_precondition", "updated_at", "details"},
    }
    for table, columns in required.items():
        found = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns <= found:
            raise RuntimeError(f"INCOMPATIBLE_EXECUTION_SCHEMA:{table}")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("FOREIGN_KEYS_DISABLED")


def create_execution_journal(conn):
    """Explicitly install journal infrastructure into a caller-approved DB."""
    conn.execute("""CREATE TABLE execution_journal (
        id INTEGER PRIMARY KEY, plan_hash TEXT NOT NULL, action_id INTEGER NOT NULL,
        operation TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
        ('intent', 'success', 'failure', 'unresolved')),
        source TEXT NOT NULL, destination TEXT, source_precondition TEXT NOT NULL,
        updated_at TEXT NOT NULL, details TEXT
    )""")
    conn.commit()


def unresolved_execution_records(conn):
    return conn.execute(
        "SELECT id, plan_hash, action_id, state FROM execution_journal "
        "WHERE state IN ('intent', 'unresolved') ORDER BY id"
    ).fetchall()


def record_execution_intent(conn, plan_hash, item):
    """Commit intent before callers may attempt any filesystem mutation."""
    if conn.in_transaction:
        raise RuntimeError("JOURNAL_REQUIRES_CLEAN_TRANSACTION")
    if not plan_hash or not item.get("source_precondition"):
        raise RuntimeError("INVALID_EXECUTION_INTENT")
    conn.execute("PRAGMA synchronous=FULL")
    try:
        cursor = conn.execute(
            "INSERT INTO execution_journal "
            "(plan_hash, action_id, operation, state, source, destination, source_precondition, updated_at) "
            "VALUES (?, ?, ?, 'intent', ?, ?, ?, ?)",
            (plan_hash, item["id"], item["action"], item["src_path"],
             item.get("dst_path"), json.dumps(item["source_precondition"], sort_keys=True), utcnow()),
        )
        conn.commit()
        return cursor.lastrowid
    except Exception:
        conn.rollback()
        raise


def record_execution_outcome(conn, journal_id, state, details=None):
    if state not in ("success", "failure", "unresolved"):
        raise ValueError("INVALID_EXECUTION_OUTCOME")
    if conn.in_transaction:
        raise RuntimeError("JOURNAL_REQUIRES_CLEAN_TRANSACTION")
    conn.execute("PRAGMA synchronous=FULL")
    try:
        cursor = conn.execute(
            "UPDATE execution_journal SET state=?, details=?, updated_at=? "
            "WHERE id=? AND state='intent'",
            (state, details, utcnow(), journal_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("JOURNAL_OUTCOME_NOT_PENDING")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def authorize_plan(db_path, authorized_roots, approval_hash, limit=None):
    """Revalidate a preview while exclusively locked; never mutate files.

    The returned snapshot is informational once the lock is released. A
    future executor must retain the lock across revalidation and mutation.
    """
    if not isinstance(approval_hash, str) or not approval_hash:
        raise RuntimeError("APPROVAL_REQUIRED")

    from backend.lock_service import acquire_lock, release_lock
    from backend.preview_service import build_execution_plan

    lock = acquire_lock("apply")
    try:
        db = Path(db_path)
        if not db.is_absolute() or not db.is_file():
            raise RuntimeError("ACTIVE_DB_NOT_FOUND")
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            validate_execution_schema(conn)
            if unresolved_execution_records(conn):
                raise RuntimeError("UNRESOLVED_EXECUTION_RECORDS")
            result = build_execution_plan(db, authorized_roots, limit=limit)
            for item in result["plan"]["actions"]:
                if item["action"] != "move":
                    raise RuntimeError("UNSUPPORTED_ACTION")
                row = conn.execute(
                    "SELECT original_path, lifecycle_state FROM files WHERE id=?",
                    (item["file_id"],),
                ).fetchone()
                if not row or row[0] != item["src_path"] or row[1] in (None, "applied", "locked", "error"):
                    raise RuntimeError("FILE_PRECONDITION_CHANGED")
            if not hmac.compare_digest(result["plan_hash"], approval_hash):
                raise RuntimeError("APPROVAL_HASH_MISMATCH")
            return result
    finally:
        release_lock(lock)

def ensure_parent(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)


# ================= ALBUM ART NORMALIZATION =================

def normalize_album_art_in_dir(
    album_dir: Path,
    *,
    max_size: int = 1024,
    min_size: int = 300,
):
    """Optionally normalize album-art files inside `album_dir`.

    This is a best-effort helper: if the optional `normalize_image`
    import is missing or normalization fails for a single file, we ignore
    the error and continue. Only common image extensions are processed.
    """
    if not normalize_image:
        return

    if not album_dir.exists() or not album_dir.is_dir():
        return

    for p in album_dir.iterdir():
        if not p.is_file():
            continue
        if p.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            continue
        try:
            normalize_image(
                p,
                max_size=max_size,
                min_size=min_size,
                allow_upscale=False,
            )
        except Exception:
            # Be permissive: art normalization is optional and should not
            # break file operations.
            pass


# ================= CORE EXECUTION =================

def execute_actions(
    db_path,
    *,
    archive_root=None,
    trash_root=None,
    dry_run=False,
    limit=None,
    normalize_art=False,
    allow_create_trash=False,  # <-- NEW (forward compatibility)
):
    """Execute pending filesystem actions from the database.

    This is the core of the application logic. It is designed to be
    idempotent and safe to retry. It is also designed to be safe to run
    concurrently with other instances of the application, as long as they
    are not modifying the same files.
    """
    # Fail closed until execution is bound to a validated approved plan.
    # In particular, a row with status=pending is not authorization.
    raise RuntimeError("APPROVED_EXECUTION_NOT_AVAILABLE")

    # Allow temporary quarantine override per run.
    # Config remains authoritative unless explicitly overridden.
    if trash_root:
        trash_root = Path(trash_root).expanduser().resolve()
        trash_root.mkdir(parents=True, exist_ok=True)
    else:
        trash_root = ensure_quarantine_exists()

    conn = connect_db(db_path)
    c = conn.cursor()
    c.execute("PRAGMA foreign_keys = ON")

    # Select pending filesystem actions from the `files` table. We only
    # consider explicit actions that were planned previously by the
    # application logic: 'move', 'archive', 'delete', 'skip'. Files that
    # are already 'applied' or 'locked' are skipped.
    query = """
        SELECT
            a.id              AS action_id,
            a.action          AS action,
            a.src_path        AS src_path,
            a.dst_path        AS dst_path,
            a.status          AS status,

            f.id              AS file_id,
            f.original_path   AS original_path,
            f.recommended_path,
            f.lifecycle_state,
            f.delete_mode

        FROM actions a
        JOIN files f ON f.id = a.file_id

        WHERE a.status = 'pending'
        AND f.lifecycle_state NOT IN ('applied','locked','error')

    """

    if limit:
        query += f" LIMIT {int(limit)}"

    rows = c.execute(query).fetchall()
    log("EXEC_LOADED_ACTIONS", count=len(rows), dry_run=dry_run)

    # Execution counters for a final summary
    summary = {
        "moved": 0,
        "archived": 0,
        "deleted": 0,
        "skipped": 0,
        "errors": 0,
    }

    for row in rows:
        action_id = row["action_id"]
        file_id = row["file_id"]
        action = row["action"]
        src = Path(row["src_path"]) if row["src_path"] else None

        try:
            if not src or not src.exists():
                # Missing source is a fatal condition for this row
                raise RuntimeError("SOURCE_MISSING")

            # ---------------- MOVE ----------------
            if action == "move":
                if not row["recommended_path"]:
                    raise RuntimeError("MISSING_RECOMMENDED_PATH")

                dst = Path(row["dst_path"] or row["recommended_path"])
                ensure_parent(dst)

                log("EXEC_MOVE", src=src, dst=dst)
                if not dry_run:
                    shutil.move(src, dst)

                # Optionally normalize album art in the destination folder
                if normalize_art:
                    normalize_album_art_in_dir(dst.parent)

                # Mark as applied and update path + timestamp
                if not dry_run:
                    c.execute("""
                        UPDATE files
                        SET original_path=?,
                            lifecycle_state='applied',
                            last_update=?
                        WHERE id=?
                    """, (str(dst), utcnow(), file_id))
                
                if not dry_run:
                    c.execute("""
                        UPDATE actions
                        SET status='applied',
                            applied_at=?
                        WHERE id=?
                    """, (utcnow(), action_id))

                summary["moved"] += 1

            # ---------------- ARCHIVE ----------------
            elif action == "archive":
                if not archive_root:
                    raise RuntimeError("ARCHIVE_ROOT_NOT_SET")

                dst = archive_root / src.name
                ensure_parent(dst)

                log("EXEC_ARCHIVE", src=src, dst=dst)
                if not dry_run:
                    shutil.move(src, dst)

                if normalize_art:
                    normalize_album_art_in_dir(dst.parent)
                if not dry_run:
                    c.execute("""
                        UPDATE files
                        SET original_path=?,
                            lifecycle_state='applied',
                            last_update=?
                        WHERE id=?
                    """, (str(dst), utcnow(), file_id))
                if not dry_run:
                    c.execute("""
                        UPDATE actions
                        SET status='applied',
                            applied_at=?
                        WHERE id=?
                    """, (utcnow(), action_id))

                summary["archived"] += 1

            # ---------------- DELETE (SOFT) ----------------
            elif action == "delete":
                delete_mode = row["delete_mode"] or "quarantine"
                if delete_mode not in ("quarantine", "permanent"):
                    raise RuntimeError(f"INVALID_DELETE_MODE: {delete_mode}")

                if delete_mode == "permanent":
                    log("EXEC_DELETE_PERMANENT", src=src)
                    if not dry_run:
                        src.unlink()
                    if not dry_run:
                        c.execute("""
                            UPDATE files
                            SET lifecycle_state='applied',
                                last_update=?
                            WHERE id=?
                        """, (utcnow(), file_id))
                    if not dry_run:
                        c.execute("""
                            UPDATE actions
                            SET status='applied',
                                applied_at=?
                            WHERE id=?
                        """, (utcnow(), action_id))

                else:
                    dst = trash_root / src.name
                    ensure_parent(dst)

                    log("EXEC_TRASH", src=src, dst=dst)
                    if not dry_run:
                        shutil.move(src, dst)
                    if not dry_run:
                        c.execute("""
                            UPDATE files
                            SET original_path=?,
                                lifecycle_state='applied',
                                last_update=?
                            WHERE id=?
                        """, (str(dst), utcnow(), file_id))
                    if not dry_run:
                        c.execute("""
                            UPDATE actions
                            SET status='applied',
                                applied_at=?
                            WHERE id=?
                        """, (utcnow(), action_id))

                summary["deleted"] += 1

            # ---------------- SKIP ----------------
            elif action == "skip":
                # Lock the file so it won't be proposed for actions again
                log("EXEC_SKIP", src=src)
                if not dry_run:
                    c.execute("""
                        UPDATE files
                        SET lifecycle_state='locked',
                            last_update=?
                        WHERE id=?
                    """, (utcnow(), file_id))
                    
                if not dry_run:
                    c.execute("""
                        UPDATE actions
                        SET status='applied',
                            applied_at=?
                        WHERE id=?
                    """, (utcnow(), action_id))
                summary["skipped"] += 1

            # Persist the per-row changes immediately so progress is
            # visible to other processes.
            if not dry_run:
                conn.commit()

        except Exception as e:
            # On any failure, record the error on the file row and continue
            err = str(e)
            log("EXEC_ERROR", id=file_id, error=err)
            if not dry_run:
                c.execute("""
                    UPDATE files
                    SET lifecycle_state='error',
                        last_update=?,
                        notes=COALESCE(notes,'') || ?
                    WHERE id=?
                """, (utcnow(), f" | exec_error:{err}", file_id))
            if not dry_run:
                c.execute("""
                    UPDATE actions
                    SET status='error',
                        error=?
                    WHERE id=?
                """, (err, action_id))

            if not dry_run:
                conn.commit()
            
            summary["errors"] += 1

    conn.close()

    log("EXEC_FINISHED")
    for k, v in summary.items():
        log("EXEC_SUMMARY_LINE", metric=k, value=v)
    
    log("EXEC_SUMMARY_END")
    return summary

# ================= CLI =================

def main():
    parser = argparse.ArgumentParser(description="Execute planned filesystem actions")
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--archive-root")
    parser.add_argument("--trash-root", default="to_trash")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument(
        "--normalize-art",
        action="store_true",
        help="Normalize album art after move/archive"
    )

    args = parser.parse_args()

    execute_actions(
        db_path=args.db,
        archive_root=args.archive_root,
        trash_root=args.trash_root,
        dry_run=args.dry_run,
        limit=args.limit,
        normalize_art=args.normalize_art,
    )

if __name__ == "__main__":
    main()

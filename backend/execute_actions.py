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
import hashlib
import stat
import sys
import uuid
from contextlib import contextmanager, nullcontext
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
        "files": {"id", "original_path", "lifecycle_state", "last_update", "bool_exists"},
        "actions": {"id", "file_id", "action", "src_path", "dst_path", "status", "error", "applied_at"},
        "execution_journal": {"id", "plan_hash", "action_id", "operation", "state", "source", "destination", "source_precondition", "updated_at", "details"},
    }
    for table, columns in required.items():
        found = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns <= found:
            raise RuntimeError(f"INCOMPATIBLE_EXECUTION_SCHEMA:{table}")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("FOREIGN_KEYS_DISABLED")


def validate_active_identity(conn, item):
    """Require the approved active record and protect destination ownership."""
    row = conn.execute(
        "SELECT original_path FROM files WHERE id=? AND bool_exists=1",
        (item["file_id"],),
    ).fetchone()

    if row is None:
        raise RuntimeError("INACTIVE_FILE_IDENTITY")

    if row[0] != item["src_path"]:
        raise RuntimeError("FILE_PRECONDITION_CHANGED")

    destination = item.get("dst_path")

    if destination and item.get("delete_mode") != "permanent":
        owner = conn.execute(
            "SELECT id FROM files WHERE original_path=? AND bool_exists=1",
            (destination,),
        ).fetchone()

        if owner is not None:
            raise RuntimeError("DESTINATION_IDENTITY_COLLISION")


def open_authorized_parent(path, authorized_roots):
    """Open an existing parent by walking from a root without symlinks.

    Returns an owned directory descriptor and a basename. This operation is
    POSIX-specific and intentionally fails closed when required flags or
    dir-fd support are unavailable. Callers must close the descriptor.
    """
    if not all(hasattr(os, flag) for flag in ("O_DIRECTORY", "O_NOFOLLOW")):
        raise RuntimeError("SAFE_DIRECTORY_HANDLES_UNSUPPORTED")
    target = Path(path)
    if not target.is_absolute() or ".." in target.parts or not target.name:
        raise RuntimeError("INVALID_DESTINATION")
    roots = []
    for value in authorized_roots:
        root = Path(value)
        if not root.is_absolute() or root.resolve() != root or not root.is_dir():
            raise RuntimeError("INVALID_AUTHORIZED_ROOT")
        if target != root and target.is_relative_to(root):
            roots.append(root)
    if not roots:
        raise RuntimeError("DESTINATION_OUTSIDE_AUTHORIZED_ROOTS")
    root = max(roots, key=lambda p: len(p.parts))
    # Walk from the filesystem root too: opening a root by its full path
    # alone would follow a symlink substituted into one of its ancestors.
    components = root.parts[1:] + target.relative_to(root).parts[:-1]
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root.anchor, flags)
    try:
        for component in components:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd, target.name
    except BaseException:
        os.close(fd)
        raise


def _create_authorized_parent(path, authorized_roots, conn, journal_id):
    """Create destination parents only after the matching intent was committed.

    The caller must hold the execution lock. Existing directories are never
    chmodded or removed. An interrupted create leaves intent for review.
    """
    if conn.in_transaction:
        raise RuntimeError("JOURNAL_NOT_COMMITTED")
    row = conn.execute(
        "SELECT destination, state, details FROM execution_journal WHERE id=?", (journal_id,)
    ).fetchone()
    if not row or row[0] != str(path) or row[1] != "intent":
        raise RuntimeError("JOURNAL_INTENT_REQUIRED")
    target = Path(path)
    if not target.is_absolute() or ".." in target.parts or not target.name:
        raise RuntimeError("INVALID_DESTINATION")
    roots = []
    for value in authorized_roots:
        root = Path(value)
        if not root.is_absolute() or root.resolve() != root or not root.is_dir():
            raise RuntimeError("INVALID_AUTHORIZED_ROOT")
        if target != root and target.is_relative_to(root):
            roots.append(root)
    if not roots:
        raise RuntimeError("DESTINATION_OUTSIDE_AUTHORIZED_ROOTS")
    root = max(roots, key=lambda p: len(p.parts))
    details = json.loads(row[2]) if row[2] else {}
    created = details.setdefault("created_directories", [])
    current_path = root
    fd, _ = open_authorized_parent(root / ".pedro-root", [root])
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        for component in target.relative_to(root).parts[:-1]:
            current_path = current_path / component
            try:
                child = os.open(component, flags, dir_fd=fd)
            except FileNotFoundError:
                os.mkdir(component, 0o755, dir_fd=fd)
                os.fsync(fd)
                created.append(str(current_path))
                conn.execute("UPDATE execution_journal SET details=?, updated_at=? WHERE id=? AND state='intent'", (json.dumps(details), utcnow(), journal_id))
                conn.commit()
                child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd, target.name
    except BaseException:
        os.close(fd)
        raise


def create_execution_journal(conn):
    """Explicitly install the authoritative journal schema."""
    from backend.db_schema import EXECUTION_JOURNAL_SQL

    conn.execute(EXECUTION_JOURNAL_SQL)
    conn.commit()


def unresolved_execution_records(conn):
    return conn.execute(
        "SELECT id, plan_hash, action_id, state FROM execution_journal "
        "WHERE state IN ('intent', 'unresolved') ORDER BY id"
    ).fetchall()


def record_execution_intent(conn, plan_hash, item, details=None, *, commit=True):
    """Commit intent before callers may attempt any filesystem mutation."""
    if commit and conn.in_transaction:
        raise RuntimeError("JOURNAL_REQUIRES_CLEAN_TRANSACTION")
    if not plan_hash or not item.get("source_precondition"):
        raise RuntimeError("INVALID_EXECUTION_INTENT")
    if commit:
        conn.execute("PRAGMA synchronous=FULL")
    try:
        cursor = conn.execute(
            "INSERT INTO execution_journal "
            "(plan_hash, action_id, operation, state, source, destination, source_precondition, updated_at, details) "
            "VALUES (?, ?, ?, 'intent', ?, ?, ?, ?, ?)",
            (plan_hash, item["id"], "quarantine" if item.get("delete_mode") == "quarantine" else item["action"], item["src_path"],
             item.get("dst_path"), json.dumps(item["source_precondition"], sort_keys=True), utcnow(), details),
        )
        if commit:
            conn.commit()
        return cursor.lastrowid
    except Exception:
        if commit:
            conn.rollback()
        raise


def record_execution_outcome(conn, journal_id, state, details=None):
    if state not in ("success", "failure", "unresolved"):
        raise ValueError("INVALID_EXECUTION_OUTCOME")
    if conn.in_transaction:
        raise RuntimeError("JOURNAL_REQUIRES_CLEAN_TRANSACTION")
    conn.execute("PRAGMA synchronous=FULL")
    try:
        old = conn.execute("SELECT details FROM execution_journal WHERE id=? AND state='intent'", (journal_id,)).fetchone()
        if old and old[0] and details:
            try:
                prior = json.loads(old[0])
            except (ValueError, TypeError):
                prior = {"previous_details": old[0]}
            if not isinstance(prior, dict):
                prior = {"previous_details": prior}
            prior["outcome_details"] = details
            details = json.dumps(prior)
        elif old and old[0] and details is None:
            details = old[0]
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


def record_precondition_rejection(conn, plan_hash, item, error):
    """Persist a rejection without creating physical execution intent."""
    if conn.in_transaction:
        raise RuntimeError("JOURNAL_REQUIRES_CLEAN_TRANSACTION")
    conn.execute("PRAGMA synchronous=FULL")
    try:
        conn.execute(
            "INSERT INTO execution_journal (plan_hash, action_id, operation, state, source, destination, source_precondition, updated_at, details) VALUES (?, ?, ?, 'failure', ?, ?, ?, ?, ?)",
            (plan_hash, item["id"], "quarantine" if item.get("delete_mode") == "quarantine" else item["action"], item["src_path"], item.get("dst_path"), json.dumps(item["source_precondition"], sort_keys=True), utcnow(), json.dumps({"phase": "precondition_rejected", "error": str(error)})),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@contextmanager
def locked_authorized_plan(db_path, authorized_roots, approval_hash, limit=None, archive_root=None, quarantine_root=None, permanent_approval=None, export_preset=None):
    """Hold execution lock through the caller's entire authorized operation."""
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
            if export_preset is not None:
                from backend.export_preview import build_export_execution_plan
                result = build_export_execution_plan(db, export_preset, authorized_roots)
            else:
                result = build_execution_plan(db, authorized_roots, limit=limit, archive_root=archive_root, quarantine_root=quarantine_root)
            from backend.playlists.resolver import get_database_identity
            if get_database_identity(conn) != result["plan"]["database_id"]:
                raise RuntimeError("DATABASE_IDENTITY_MISMATCH")
            for item in result["plan"]["actions"]:
                if item["action"] not in ("move", "copy", "archive", "quarantine", "delete"):
                    raise RuntimeError("UNSUPPORTED_ACTION")
                validate_active_identity(conn, item)
                row = conn.execute(
                    "SELECT original_path, lifecycle_state FROM files WHERE id=? AND bool_exists=1",
                    (item["file_id"],),
                ).fetchone()
                excluded = (None, "locked", "error") if export_preset is not None else (None, "applied", "locked", "error")
                if item["action"] == "delete" and row and row[1] == "applied":
                    marked = conn.execute("SELECT mark_delete FROM files WHERE id=?", (item["file_id"],)).fetchone()
                    if marked and marked[0] == 1:
                        excluded = (None, "locked", "error")
                if not row or row[0] != item["src_path"] or row[1] in excluded:
                    raise RuntimeError("FILE_PRECONDITION_CHANGED")
            if not hmac.compare_digest(result["plan_hash"], approval_hash):
                raise RuntimeError("APPROVAL_HASH_MISMATCH")
            if any(item.get("delete_mode") == "permanent" for item in result["plan"]["actions"]):
                if not isinstance(permanent_approval, str) or not hmac.compare_digest(result["plan_hash"], permanent_approval):
                    raise RuntimeError("PERMANENT_DELETE_AUTHORIZATION_REQUIRED")
            from backend.capacity import capacity_report
            capacity_report(result["plan"]["actions"], authorized_roots, enforce=True)
            yield result
    finally:
        release_lock(lock)


def authorize_plan(db_path, authorized_roots, approval_hash, limit=None):
    """Validate without mutation; returned snapshot is not a lock lease."""
    with locked_authorized_plan(db_path, authorized_roots, approval_hash, limit) as result:
        return result


from backend.fs_atomic import rename_noreplace as _rename_noreplace


def _digest_fd(fd):
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        data = os.read(fd, 1024 * 1024)
        if not data:
            return digest.hexdigest()
        digest.update(data)


def _verify_parent_path(path, roots, held_fd):
    current_fd, _ = open_authorized_parent(path, roots)
    try:
        held = os.fstat(held_fd)
        current = os.fstat(current_fd)
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            raise RuntimeError("DIRECTORY_LOCATION_CHANGED")
    finally:
        os.close(current_fd)


def _known_unmoved(source_dir, source_name, dest_dir, dest_name, source_fd, expected):
    """Conservatively identify a failure where the approved source remains."""
    try:
        source = os.stat(source_name, dir_fd=source_dir, follow_symlinks=False)
        if (source.st_dev, source.st_ino, source.st_size, source.st_mtime_ns) != (
            expected["device"], expected["inode"], expected["size"], expected["mtime_ns"]
        ) or _digest_fd(source_fd) != expected["sha256"]:
            return False
        try:
            destination = os.stat(dest_name, dir_fd=dest_dir, follow_symlinks=False)
        except FileNotFoundError:
            return True
        return (destination.st_dev, destination.st_ino) != (source.st_dev, source.st_ino)
    except OSError:
        return False


def _copy_across(source_fd, source_dir, source_name, dest_dir, dest_name, temp_name, expected, item, roots, preserve_source=False):
    """Copy via an exclusive destination-local temporary file; leave artifacts on failure."""
    temp_fd = os.open(temp_name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=dest_dir)
    try:
        source_stat = os.fstat(source_fd)
        if source_stat.st_nlink != 1:
            raise RuntimeError("CROSS_FILESYSTEM_HARDLINKS_UNSUPPORTED")
        if not hasattr(os, "listxattr") or os.listxattr(source_fd):
            raise RuntimeError("CROSS_FILESYSTEM_EXTENDED_METADATA_UNSUPPORTED")
        temporary_stat = os.fstat(temp_fd)
        if (temporary_stat.st_uid, temporary_stat.st_gid) != (source_stat.st_uid, source_stat.st_gid):
            raise RuntimeError("CROSS_FILESYSTEM_OWNERSHIP_UNSUPPORTED")
        os.lseek(source_fd, 0, os.SEEK_SET)
        while True:
            chunk = os.read(source_fd, 1024 * 1024)
            if not chunk:
                break
            view = memoryview(chunk)
            while view:
                count = os.write(temp_fd, view)
                if count <= 0:
                    raise OSError("COPY_WRITE_FAILED")
                view = view[count:]
        os.fchmod(temp_fd, stat.S_IMODE(source_stat.st_mode))
        os.utime(temp_fd, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
        os.fsync(temp_fd)
        os.fsync(dest_dir)
        if _digest_fd(temp_fd) != expected["sha256"]:
            raise RuntimeError("COPY_VERIFICATION_FAILED")
        _verify_parent_path(item["dst_path"], roots, dest_dir)
        staged = os.stat(temp_name, dir_fd=dest_dir, follow_symlinks=False)
        if not os.path.samestat(staged, temporary_stat) or staged.st_nlink != 1:
            raise RuntimeError("TEMPORARY_FILE_CHANGED")
        _verify_parent_path(item["src_path"], roots, source_dir)
        current = os.stat(source_name, dir_fd=source_dir, follow_symlinks=False)
        if not os.path.samestat(current, source_stat) or current.st_ctime_ns != source_stat.st_ctime_ns:
            raise RuntimeError("SOURCE_PRECONDITION_CHANGED")
        _rename_noreplace(dest_dir, temp_name, dest_dir, dest_name)
        os.fsync(dest_dir)
        _verify_parent_path(item["dst_path"], roots, dest_dir)
        final = os.stat(dest_name, dir_fd=dest_dir, follow_symlinks=False)
        temp = os.fstat(temp_fd)
        if (final.st_dev, final.st_ino, final.st_size) != (temp.st_dev, temp.st_ino, expected["size"]) or _digest_fd(temp_fd) != expected["sha256"]:
            raise RuntimeError("DESTINATION_VERIFICATION_FAILED")
        _verify_parent_path(item["src_path"], roots, source_dir)
        current = os.stat(source_name, dir_fd=source_dir, follow_symlinks=False)
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (expected["device"], expected["inode"], expected["size"], expected["mtime_ns"]) or _digest_fd(source_fd) != expected["sha256"]:
            raise RuntimeError("SOURCE_PRECONDITION_CHANGED")
        if not preserve_source:
            os.unlink(source_name, dir_fd=source_dir)
            os.fsync(source_dir)
        return final
    finally:
        os.close(temp_fd)


def _same_filesystem(source_stat, dest_dir):
    return source_stat.st_dev == os.fstat(dest_dir).st_dev


def _require_bound_action(conn, item, binding):
    from backend.lock_service import require_owned
    from backend.playlists.resolver import get_database_identity

    require_owned("workstation-scan")
    require_owned("apply")
    run, ordinal, database_id = binding
    if item["action"] != "copy" or get_database_identity(conn) != database_id:
        raise RuntimeError("INVALID_BOUND_COPY")
    row = conn.execute(
        "SELECT o.run_uuid, o.ordinal, r.database_id FROM organization_operations o "
        "JOIN organization_runs r ON r.run_uuid=o.run_uuid "
        "JOIN pedro_environment e ON e.id=1 AND e.last_scan_uuid=r.scan_uuid "
        "WHERE o.action_id=?", (item["id"],),
    ).fetchone()
    if row != (run, ordinal, database_id):
        raise RuntimeError("BINDING_CHANGED")


def execute_bound_copy(db_path, roots, plan_hash, plan):
    """Internal executor for a freshly authorized local binding under both locks.

    Never promote bound actions into the ordinary execution queue. Stop on
    the first exception and leave uncertain intents for explicit inspection.
    """
    from contextlib import closing
    from backend.capacity import capacity_report
    from backend.lock_service import require_owned
    from backend.preview_service import build_execution_plan

    require_owned("workstation-scan")
    require_owned("apply")
    if sys.platform != "linux":
        raise RuntimeError("UNSUPPORTED_PLATFORM")
    source, destination = map(Path, roots)
    if source.is_relative_to(destination) or destination.is_relative_to(source):
        raise RuntimeError("OVERLAPPING_ROOTS")
    roots = [str(source), str(destination)]
    db = Path(db_path)
    if not plan["actions"] or db.resolve(strict=True) != db:
        raise RuntimeError("INVALID_BOUND_COPY")
    outcomes = []
    with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        validate_execution_schema(conn)
        row = conn.execute(
            "SELECT run_uuid FROM organization_operations WHERE action_id=?",
            (plan["actions"][0]["id"],),
        ).fetchone()
        if not row:
            raise RuntimeError("BOUND_PLAN_INCOMPLETE")
        run = row[0]
        rebuilt = build_execution_plan(db, roots, binding_run_uuid=run)
        if rebuilt["plan"] != plan or not hmac.compare_digest(rebuilt["plan_hash"], plan_hash):
            raise RuntimeError("BOUND_PLAN_CHANGED")
        actions = rebuilt["plan"]["actions"]
        if unresolved_execution_records(conn) or conn.execute(
            "SELECT 1 FROM execution_journal j JOIN organization_operations o "
            "ON o.action_id=j.action_id WHERE o.run_uuid=? LIMIT 1", (run,),
        ).fetchone():
            raise RuntimeError("EXECUTION_ALREADY_RECORDED")
        for ordinal, item in enumerate(actions):
            _require_bound_action(conn, item, (run, ordinal, plan["database_id"]))
            if (not Path(item["src_path"]).is_relative_to(source)
                    or not Path(item["dst_path"]).is_relative_to(destination)):
                raise RuntimeError("BOUND_ROOT_MISMATCH")
            # Reject known unsupported metadata before even the first intent.
            src = Path(item["src_path"])
            info = src.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RuntimeError("UNSUPPORTED_BOUND_SOURCE")
            if info.st_mode & (stat.S_ISUID | stat.S_ISGID) or os.listxattr(src, follow_symlinks=False):
                raise RuntimeError("CROSS_FILESYSTEM_EXTENDED_METADATA_UNSUPPORTED")
        capacity_report(actions, roots, enforce=True)

        for ordinal, item in enumerate(actions):
            binding = (run, ordinal, plan["database_id"])
            parent = Path(item["dst_path"]).parent
            temp_name = f".pedro-copy-{uuid.uuid4().hex}.tmp"
            details = json.dumps({"run_uuid": run, "destination_parent": str(parent),
                                  "temporary_path": str(parent / temp_name)})
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM execution_journal WHERE action_id=?",
                                (item["id"],)).fetchone():
                    raise RuntimeError("EXECUTION_ALREADY_RECORDED")
                journal_id = record_execution_intent(conn, plan_hash, item, details, commit=False)
                _validate_final_preconditions(conn, item, journal_id, plan_hash, binding=binding)
            fd, _ = _create_authorized_parent(item["dst_path"], roots, conn, journal_id)
            os.close(fd)
            outcomes.append(_execute_locked_move(
                db, roots, plan_hash, item, journal_id, temp_name, binding=binding,
            ))
    return outcomes


def _validate_final_preconditions(conn, item, journal_id, approval_hash, *, binding=None):
    """Revalidate approved database state under the write reservation."""
    if not conn.in_transaction:
        raise RuntimeError("EXECUTION_TRANSACTION_REQUIRED")

    validate_active_identity(conn, item)

    is_export = bool(item.get("export_action"))
    expected_status = "export_pending" if is_export else "pending"
    if binding is not None:
        _require_bound_action(conn, item, binding)
        expected_status = "binding_pending"

    row = conn.execute(
        "SELECT file_id, action, src_path, dst_path, status "
        "FROM actions WHERE id=?",
        (item["id"],),
    ).fetchone()

    if row != (
        item["file_id"],
        item["action"],
        item["src_path"],
        item.get("stored_dst_path", item["dst_path"]),
        expected_status,
    ):
        raise RuntimeError("ACTION_PRECONDITION_CHANGED")

    file_row = conn.execute(
        "SELECT original_path, lifecycle_state "
        "FROM files WHERE id=? AND bool_exists=1",
        (item["file_id"],),
    ).fetchone()

    excluded = (
        (None, "locked", "error")
        if is_export
        else (None, "applied", "locked", "error")
    )

    if (
        item["action"] == "delete"
        and file_row
        and file_row[1] == "applied"
    ):
        marked = conn.execute(
            "SELECT mark_delete FROM files WHERE id=?",
            (item["file_id"],),
        ).fetchone()

        if marked and marked[0] == 1:
            excluded = (None, "locked", "error")

    if (
        not file_row
        or file_row[0] != item["src_path"]
        or file_row[1] in excluded
    ):
        raise RuntimeError("FILE_PRECONDITION_CHANGED")

    if item["action"] == "delete":
        mode = conn.execute(
            "SELECT delete_mode FROM files "
            "WHERE id=? AND bool_exists=1",
            (item["file_id"],),
        ).fetchone()

        if not mode or (mode[0] or "quarantine") != item["delete_mode"]:
            raise RuntimeError("DELETE_MODE_CHANGED")

    unresolved = unresolved_execution_records(conn)

    if len(unresolved) != 1 or unresolved[0][0] != journal_id:
        raise RuntimeError("UNRESOLVED_EXECUTION_RECORDS")

    journal = conn.execute(
        "SELECT plan_hash, action_id, operation, state, "
        "source, destination, source_precondition "
        "FROM execution_journal WHERE id=?",
        (journal_id,),
    ).fetchone()

    expected_operation = (
        "quarantine"
        if item.get("delete_mode") == "quarantine"
        else item["action"]
    )

    expected_journal = (
        approval_hash,
        item["id"],
        expected_operation,
        "intent",
        item["src_path"],
        item.get("dst_path"),
        json.dumps(item["source_precondition"], sort_keys=True),
    )

    if journal != expected_journal:
        raise RuntimeError("JOURNAL_PRECONDITION_CHANGED")


def _execute_locked_move(db_path, authorized_roots, approval_hash, item, journal_id=None, temp_name=None, *, binding=None):
    """Execute an already-authorized action while the caller holds the lock."""
    if sys.platform != "linux":
        raise RuntimeError("UNSUPPORTED_PLATFORM")
    with nullcontext({"plan": {"actions": [item]}}) as result:
        actions = result["plan"]["actions"]
        if len(actions) != 1 or actions[0]["action"] not in ("move", "copy", "archive", "quarantine", "delete") or actions[0].get("delete_mode") == "permanent":
            raise RuntimeError("UNSUPPORTED_ACTION")
        item = actions[0]
        source_dir, source_name = open_authorized_parent(item["src_path"], authorized_roots)
        try:
            dest_dir, dest_name = open_authorized_parent(item["dst_path"], authorized_roots)
            try:
                source_fd = os.open(source_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_dir)
                try:
                    st = os.fstat(source_fd)
                    expected = item["source_precondition"]
                    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != (expected["device"], expected["inode"], expected["size"], expected["mtime_ns"]) or _digest_fd(source_fd) != expected["sha256"]:
                        raise RuntimeError("SOURCE_PRECONDITION_CHANGED")
                    cross_device = item["action"] == "copy" or not _same_filesystem(st, dest_dir)
                    temp_name = (temp_name or f".pedro-move-{uuid.uuid4().hex}.tmp") if cross_device else None
                    current = os.stat(source_name, dir_fd=source_dir, follow_symlinks=False)
                    if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns):
                        raise RuntimeError("SOURCE_PRECONDITION_CHANGED")
                    with sqlite3.connect(Path(db_path).as_uri() + "?mode=rw", uri=True) as conn:
                        conn.execute("PRAGMA foreign_keys=ON")
                        validate_execution_schema(conn)
                        validate_active_identity(conn, item)
                        unresolved = unresolved_execution_records(conn)
                        if unresolved and not (journal_id is not None and len(unresolved) == 1 and unresolved[0][0] == journal_id):
                            raise RuntimeError("UNRESOLVED_EXECUTION_RECORDS")
                        details = json.dumps({"temporary_path": str(Path(item["dst_path"]).parent / temp_name)}) if temp_name else None
                        if journal_id is None:
                            journal_id = record_execution_intent(conn, approval_hash, item, details) if details else record_execution_intent(conn, approval_hash, item)
                        conn.execute("PRAGMA synchronous=FULL")
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            _validate_final_preconditions(conn, item, journal_id, approval_hash, binding=binding)
                            _verify_parent_path(item["src_path"], authorized_roots, source_dir)
                            _verify_parent_path(item["dst_path"], authorized_roots, dest_dir)
                            current = os.stat(source_name, dir_fd=source_dir, follow_symlinks=False)
                            if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) or _digest_fd(source_fd) != expected["sha256"]:
                                raise RuntimeError("SOURCE_PRECONDITION_CHANGED")
                            if cross_device:
                                from backend.capacity import capacity_report
                                capacity_report([item], authorized_roots, enforce=True)
                                copied = _copy_across(source_fd, source_dir, source_name, dest_dir, dest_name, temp_name, expected, item, authorized_roots, preserve_source=item["action"] == "copy")
                            else:
                                _rename_noreplace(source_dir, source_name, dest_dir, dest_name)
                        except Exception as error:
                            conn.rollback()
                            # A success reported as an exception, a replacement,
                            # or relocated parent must never be called failure.
                            try:
                                from backend.capacity import CapacityError
                                if isinstance(error, CapacityError):
                                    record_execution_outcome(conn, journal_id, "failure", json.dumps(error.diagnostic))
                                    raise
                                _verify_parent_path(item["src_path"], authorized_roots, source_dir)
                                _verify_parent_path(item["dst_path"], authorized_roots, dest_dir)
                                if not cross_device and _known_unmoved(source_dir, source_name, dest_dir, dest_name, source_fd, expected):
                                    record_execution_outcome(conn, journal_id, "failure", str(error))
                            except Exception:
                                pass  # retain intent if either inspection or journal write fails
                            raise
                        os.fsync(source_dir)
                        os.fsync(dest_dir)
                        _verify_parent_path(item["dst_path"], authorized_roots, dest_dir)
                        _verify_parent_path(item["src_path"], authorized_roots, source_dir)
                        target = os.stat(dest_name, dir_fd=dest_dir, follow_symlinks=False)
                        expected_target = copied if cross_device else st
                        if (target.st_dev, target.st_ino, target.st_size, target.st_mtime_ns) != (expected_target.st_dev, expected_target.st_ino, expected_target.st_size, expected_target.st_mtime_ns) or _digest_fd(source_fd) != expected["sha256"]:
                            raise RuntimeError("DESTINATION_VERIFICATION_FAILED")
                        try:
                            remaining = os.stat(source_name, dir_fd=source_dir, follow_symlinks=False)
                        except FileNotFoundError:
                            if item["action"] == "copy":
                                raise RuntimeError("SOURCE_MISSING_AFTER_COPY")
                        else:
                            if item["action"] != "copy":
                                raise RuntimeError("SOURCE_STILL_EXISTS")
                            if (remaining.st_dev, remaining.st_ino, remaining.st_size, remaining.st_mtime_ns) != (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns):
                                raise RuntimeError("SOURCE_PRECONDITION_CHANGED")
                        now = utcnow()
                        with conn:
                            previous_file = conn.execute("SELECT original_path, lifecycle_state, last_update, bool_exists FROM files WHERE id=?", (item["file_id"],)).fetchone()
                            if previous_file is None:
                                raise RuntimeError("FILE_PRECONDITION_CHANGED")
                            expected_status = "export_pending" if item.get("export_action") else "pending"
                            if binding is not None:
                                expected_status = "binding_pending"
                            a = conn.execute("UPDATE actions SET status='applied', applied_at=?, dst_path=? WHERE id=? AND status=? AND src_path=? AND dst_path IS ?", (now, item["dst_path"], item["id"], expected_status, item["src_path"], item.get("stored_dst_path", item["dst_path"])))
                            if item["action"] == "copy":
                                file_ok = conn.execute("SELECT 1 FROM files WHERE id=? AND original_path=? AND bool_exists=1", (item["file_id"], item["src_path"])).fetchone() is not None
                            else:
                                f = conn.execute("UPDATE files SET original_path=?, bool_exists=1, lifecycle_state='applied', last_update=? WHERE id=? AND original_path=? AND bool_exists=1", (item["dst_path"], now, item["file_id"], item["src_path"]))
                                file_ok = f.rowcount == 1
                            journal_row = conn.execute("SELECT details FROM execution_journal WHERE id=? AND state='intent'", (journal_id,)).fetchone()
                            if journal_row is None:
                                raise RuntimeError("JOURNAL_OUTCOME_NOT_PENDING")
                            journal_details = json.loads(journal_row[0]) if journal_row[0] else {}
                            if not isinstance(journal_details, dict):
                                raise RuntimeError("INVALID_JOURNAL_DETAILS")
                            journal_details["previous_file_state"] = dict(zip(("original_path", "lifecycle_state", "last_update", "bool_exists"), previous_file))
                            journal_details["destination_identity"] = {
                                "device": target.st_dev, "inode": target.st_ino,
                                "size": target.st_size, "mtime_ns": target.st_mtime_ns,
                                "sha256": expected["sha256"],
                            }
                            j = conn.execute("UPDATE execution_journal SET state='success', updated_at=?, details=? WHERE id=? AND state='intent'", (now, json.dumps(journal_details, sort_keys=True), journal_id))
                            if a.rowcount != 1 or not file_ok or j.rowcount != 1:
                                raise RuntimeError("RECONCILIATION_FAILED")
                        return {"action_id": item["id"], "journal_id": journal_id, "status": "applied"}
                finally:
                    os.close(source_fd)
            finally:
                os.close(dest_dir)
        finally:
            os.close(source_dir)


def execute_single_move(db_path, authorized_roots, approval_hash):
    with locked_authorized_plan(db_path, authorized_roots, approval_hash) as result:
        actions = result["plan"]["actions"]
        if len(actions) != 1 or actions[0]["action"] != "move":
            raise RuntimeError("SINGLE_MOVE_REQUIRED")
        return _execute_locked_move(db_path, authorized_roots, approval_hash, actions[0])


def _execute_locked_delete(db_path, authorized_roots, item, journal_id, approval_hash):
    """Permanently remove one separately authorized file; intent already committed."""
    parent, name = open_authorized_parent(
        item["src_path"], authorized_roots
    )
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW,
            dir_fd=parent,
        )
        try:
            expected = item["source_precondition"]
            identity = (
                expected["device"],
                expected["inode"],
                expected["size"],
                expected["mtime_ns"],
            )

            with sqlite3.connect(
                Path(db_path).as_uri() + "?mode=rw",
                uri=True,
            ) as conn:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA synchronous=FULL")

                validate_execution_schema(conn)

                conn.execute("BEGIN IMMEDIATE")

                _validate_final_preconditions(conn, item, journal_id, approval_hash)

                current = os.fstat(fd)

                if (
                    not stat.S_ISREG(current.st_mode)
                    or (
                        current.st_dev,
                        current.st_ino,
                        current.st_size,
                        current.st_mtime_ns,
                    ) != identity
                    or _digest_fd(fd) != expected["sha256"]
                ):
                    raise RuntimeError("SOURCE_PRECONDITION_CHANGED")

                _verify_parent_path(
                    item["src_path"], authorized_roots, parent
                )

                current = os.stat(
                    name,
                    dir_fd=parent,
                    follow_symlinks=False,
                )

                if (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                ) != identity:
                    raise RuntimeError("SOURCE_PRECONDITION_CHANGED")

                os.unlink(name, dir_fd=parent)
                os.fsync(parent)

                _verify_parent_path(
                    item["src_path"], authorized_roots, parent
                )

                try:
                    os.stat(
                        name,
                        dir_fd=parent,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    pass
                else:
                    raise RuntimeError("SOURCE_STILL_EXISTS")

                now = utcnow()

                action = conn.execute(
                    "UPDATE actions SET status='applied', applied_at=? "
                    "WHERE id=? AND status='pending' AND action='delete'",
                    (now, item["id"]),
                )

                file = conn.execute(
                    "UPDATE files SET bool_exists=0, "
                    "lifecycle_state='applied', last_update=? "
                    "WHERE id=? AND original_path=? "
                    "AND bool_exists=1 AND delete_mode='permanent'",
                    (now, item["file_id"], item["src_path"]),
                )

                journal = conn.execute(
                    "UPDATE execution_journal "
                    "SET state='success', updated_at=? "
                    "WHERE id=? AND state='intent'",
                    (now, journal_id),
                )

                if (
                    action.rowcount != 1
                    or file.rowcount != 1
                    or journal.rowcount != 1
                ):
                    raise RuntimeError("RECONCILIATION_FAILED")
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def execute_move_batch(db_path, authorized_roots, approval_hash, archive_root=None, quarantine_root=None, permanent_approval=None, export_preset=None):
    """Execute one approved plan under one lock, stopping at first failure."""
    if sys.platform != "linux":
        raise RuntimeError("UNSUPPORTED_PLATFORM")
    with locked_authorized_plan(db_path, authorized_roots, approval_hash, archive_root=archive_root, quarantine_root=quarantine_root, permanent_approval=permanent_approval, export_preset=export_preset) as plan:
        items = plan["plan"]["actions"]
        summary = {"successful": [], "failed": [], "unresolved": [], "unattempted": []}
        for index, item in enumerate(items):
            report_id = item["file_id"] if export_preset is not None else item["id"]
            report_key = "file_id" if export_preset is not None else "action_id"
            journal_id = None
            preconditions_passed = False
            try:
                from backend.capacity import capacity_report
                capacity_report([item], authorized_roots, enforce=True)
                # Check the approved row and source immediately before intent.
                with sqlite3.connect(Path(db_path).as_uri() + "?mode=rw", uri=True) as conn:
                    conn.execute("PRAGMA foreign_keys=ON")
                    validate_execution_schema(conn)
                    validate_active_identity(conn, item)
                    if export_preset is None:
                        row = conn.execute("SELECT file_id, action, src_path, dst_path, status FROM actions WHERE id=?", (item["id"],)).fetchone()
                        if row != (item["file_id"], item["action"], item["src_path"], item.get("stored_dst_path", item["dst_path"]), "pending"):
                            raise RuntimeError("ACTION_PRECONDITION_CHANGED")
                    file_row = conn.execute("SELECT original_path, lifecycle_state FROM files WHERE id=? AND bool_exists=1", (item["file_id"],)).fetchone()
                    excluded = (None, "locked", "error") if export_preset is not None else (None, "applied", "locked", "error")
                    if item["action"] == "delete" and file_row and file_row[1] == "applied":
                        marked = conn.execute("SELECT mark_delete FROM files WHERE id=?", (item["file_id"],)).fetchone()
                        if marked and marked[0] == 1:
                            excluded = (None, "locked", "error")
                    if not file_row or file_row[0] != item["src_path"] or file_row[1] in excluded:
                        raise RuntimeError("FILE_PRECONDITION_CHANGED")
                    if item["action"] == "delete":
                        mode = conn.execute("SELECT delete_mode FROM files WHERE id=?", (item["file_id"],)).fetchone()
                        if not mode or (mode[0] or "quarantine") != item["delete_mode"]:
                            raise RuntimeError("DELETE_MODE_CHANGED")
                    source = Path(item["src_path"])
                    st = source.stat()
                    expected = item["source_precondition"]
                    if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != (expected["device"], expected["inode"], expected["size"], expected["mtime_ns"]):
                        raise RuntimeError("SOURCE_PRECONDITION_CHANGED")
                    with source.open("rb") as stream:
                        digest = hashlib.sha256()
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(chunk)
                        if digest.hexdigest() != expected["sha256"]:
                            raise RuntimeError("SOURCE_PRECONDITION_CHANGED")
                    preconditions_passed = True
                    temp_name = f".pedro-move-{uuid.uuid4().hex}.tmp"
                    details = None if item.get("delete_mode") == "permanent" else json.dumps({"temporary_path": str(Path(item["dst_path"]).parent / temp_name), "destination_parent": str(Path(item["dst_path"]).parent)})
                    if export_preset is not None:
                        conn.execute("PRAGMA synchronous=FULL")
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            item = dict(item)
                            columns = {row[1] for row in conn.execute("PRAGMA table_info(actions)")}
                            if "created_at" in columns:
                                cursor = conn.execute("INSERT INTO actions (file_id, action, src_path, dst_path, status, created_at) VALUES (?, 'copy', ?, ?, 'export_pending', ?)", (item["file_id"], item["src_path"], item["dst_path"], utcnow()))
                            else:
                                cursor = conn.execute("INSERT INTO actions (file_id, action, src_path, dst_path, status) VALUES (?, 'copy', ?, ?, 'export_pending')", (item["file_id"], item["src_path"], item["dst_path"]))
                            item["id"] = cursor.lastrowid
                            item["export_action"] = True
                            journal_id = record_execution_intent(conn, approval_hash, item, details, commit=False)
                            conn.commit()
                        except BaseException:
                            conn.rollback()
                            journal_id = None
                            raise
                    else:
                        journal_id = record_execution_intent(conn, approval_hash, item, details)
                    if item.get("delete_mode") != "permanent":
                        fd, _ = _create_authorized_parent(item["dst_path"], authorized_roots, conn, journal_id)
                        os.close(fd)
                if item.get("delete_mode") == "permanent":
                    _execute_locked_delete(db_path, authorized_roots, item, journal_id, approval_hash)
                else:
                    _execute_locked_move(db_path, authorized_roots, approval_hash, item, journal_id, temp_name)
                summary["successful"].append(report_id)
            except Exception as error:
                state = None
                if journal_id is not None:
                    with sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True) as conn:
                        row = conn.execute("SELECT state FROM execution_journal WHERE id=?", (journal_id,)).fetchone()
                        state = row[0] if row else None
                elif not preconditions_passed:
                    try:
                        with sqlite3.connect(Path(db_path).as_uri() + "?mode=rw", uri=True) as conn:
                            record_precondition_rejection(conn, approval_hash, item, error)
                    except Exception as audit_error:
                        summary["unresolved"].append({report_key: report_id, "error": f"AUDIT_WRITE_FAILED: {audit_error}; original: {error}"})
                        summary["unattempted"] = [a["file_id"] if export_preset is not None else a["id"] for a in items[index + 1:]]
                        break
                else:
                    summary["unresolved"].append({report_key: report_id, "error": f"INTENT_WRITE_FAILED: {error}"})
                    summary["unattempted"] = [a["file_id"] if export_preset is not None else a["id"] for a in items[index + 1:]]
                    break
                bucket = "unresolved" if journal_id is not None and state != "failure" else "failed"
                from backend.capacity import CapacityError
                diagnostic = error.diagnostic if isinstance(error, CapacityError) else str(error)
                summary[bucket].append({report_key: report_id, "error": diagnostic})
                summary["unattempted"] = [a["file_id"] if export_preset is not None else a["id"] for a in items[index + 1:]]
                break
        return summary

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

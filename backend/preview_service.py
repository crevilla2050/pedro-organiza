import sqlite3
import hashlib
import json
import os
from pathlib import Path
from backend.reserved_paths import is_reserved
from backend.db_state import get_active_db
from backend.playlists.resolver import get_database_identity


def build_execution_plan(db_path, authorized_roots, limit=None, archive_root=None, quarantine_root=None, binding_run_uuid=None):
    """Create a read-only snapshot; its hash is not execution authorization."""
    db = Path(db_path)
    if not db.is_absolute() or not db.is_file():
        raise RuntimeError("ACTIVE_DB_NOT_FOUND")
    roots = []
    for value in authorized_roots:
        path = Path(value)
        if not path.is_absolute() or not path.is_dir() or path.resolve() != path:
            raise RuntimeError("INVALID_AUTHORIZED_ROOT")
        roots.append(str(path))
    if not roots:
        raise RuntimeError("AUTHORIZED_ROOT_REQUIRED")
    role_roots = {}
    for role, value in (("archive", archive_root), ("quarantine", quarantine_root)):
        if value is not None:
            root = Path(value)
            if not root.is_absolute() or root.resolve() != root or not root.is_dir() or str(root) not in roots:
                raise RuntimeError("INVALID_OPERATION_ROOT")
            role_roots[role] = str(root)
    if limit is not None and limit <= 0:
        raise RuntimeError("INVALID_LIMIT")
    uri = db.as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(actions)")}
        required = {"id", "file_id", "action", "src_path", "dst_path", "status"}
        if not required <= cols:
            raise RuntimeError("INCOMPATIBLE_ACTION_SCHEMA")
        try:
            database_id = get_database_identity(conn)
        except sqlite3.Error as exc:
            raise RuntimeError("INVALID_DATABASE_IDENTITY") from exc
        if binding_run_uuid is None:
            query = "SELECT id, file_id, action, src_path, dst_path FROM actions WHERE status='pending' ORDER BY id"
            rows = conn.execute(query + (" LIMIT ?" if limit else ""), (limit,) if limit else ()).fetchall()
        else:
            from backend.db_schema import validate_database_id
            validate_database_id(binding_run_uuid)
            if limit is not None or archive_root is not None or quarantine_root is not None:
                raise RuntimeError("INVALID_BOUND_PREVIEW")
            count = conn.execute("SELECT count(*) FROM organization_operations WHERE run_uuid=?", (binding_run_uuid,)).fetchone()[0]
            rows = conn.execute("SELECT a.id,a.file_id,a.action,a.src_path,a.dst_path FROM organization_operations o JOIN actions a ON a.id=o.action_id WHERE o.run_uuid=? AND a.status='binding_pending' ORDER BY o.ordinal", (binding_run_uuid,)).fetchall()
            if not count or len(rows) != count:
                raise RuntimeError("BOUND_PLAN_INCOMPLETE")
        file_columns = {
            r[1] for r in conn.execute("PRAGMA table_info(files)")
        }
        if not {"id", "original_path", "bool_exists"} <= file_columns:
            raise RuntimeError("INCOMPATIBLE_FILE_IDENTITY_SCHEMA")

        active_paths = {
            r[0] for r in conn.execute(
                "SELECT original_path FROM files WHERE bool_exists=1"
            )
        }

        delete_modes = {}
        for row in rows:
            identity = conn.execute(
                "SELECT original_path FROM files "
                "WHERE id=? AND bool_exists=1",
                (row["file_id"],),
            ).fetchone()

            if identity is None:
                raise RuntimeError("INACTIVE_FILE_IDENTITY")

            if identity[0] != row["src_path"]:
                raise RuntimeError("FILE_PRECONDITION_CHANGED")

            if row["action"] == "delete":
                columns = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
                if "delete_mode" not in columns:
                    raise RuntimeError("INCOMPATIBLE_DELETE_SCHEMA")
                file_row = conn.execute("SELECT delete_mode FROM files WHERE id=?", (row["file_id"],)).fetchone()
                if file_row is None or file_row[0] not in (None, "quarantine", "permanent"):
                    raise RuntimeError("INVALID_DELETE_MODE")
                delete_modes[row["id"]] = file_row[0] or "quarantine"
    items = []
    destinations = set()
    for row in rows:
        source = Path(row["src_path"] or "")
        if is_reserved(source):
            raise RuntimeError("RESERVED_SOURCE")
        if not source.is_absolute() or source.resolve() != source or not source.is_file():
            raise RuntimeError("INVALID_SOURCE")
        if not any(source.is_relative_to(Path(root)) for root in roots):
            raise RuntimeError("SOURCE_OUTSIDE_AUTHORIZED_ROOTS")
        action = row["action"]
        if action not in ("move", "copy", "archive", "quarantine", "delete"):
            raise RuntimeError("UNSUPPORTED_ACTION")
        mode = delete_modes.get(row["id"])
        role = "archive" if action == "archive" else "quarantine" if action == "quarantine" or mode == "quarantine" else None
        default_deleted = action == "delete" and mode == "quarantine" and "quarantine" not in role_roots
        if role and role not in role_roots and not default_deleted:
            raise RuntimeError("OPERATION_ROOT_REQUIRED")
        if action != "delete" or mode == "quarantine":
            raw_dst = row["dst_path"]
            if default_deleted:
                containing = max((Path(root) for root in roots if source.is_relative_to(Path(root))), key=lambda root: len(root.parts))
                raw_dst = str(containing / ".deleted_files" / f"{row['file_id']}-{source.name}")
                role = None
            elif not raw_dst and mode == "quarantine":
                raw_dst = str(Path(role_roots["quarantine"]) / f"{row['file_id']}-{source.name}")
            if not raw_dst:
                raise RuntimeError("INVALID_DESTINATION")
            dst = Path(raw_dst)
            if not dst.is_absolute() or ".." in dst.parts or dst.resolve() != dst:
                raise RuntimeError("INVALID_DESTINATION")
            if not any(dst.is_relative_to(Path(root)) and dst != Path(root) for root in roots):
                raise RuntimeError("DESTINATION_OUTSIDE_AUTHORIZED_ROOTS")
            if role and (not dst.is_relative_to(Path(role_roots[role])) or dst == Path(role_roots[role])):
                raise RuntimeError("DESTINATION_OUTSIDE_OPERATION_ROOT")
            if dst == source or dst.exists() or dst.is_symlink() or str(dst) in destinations:
                raise RuntimeError("DESTINATION_COLLISION")
            if str(dst) in active_paths:
                raise RuntimeError("DESTINATION_IDENTITY_COLLISION")
            destinations.add(str(dst))
        st = source.stat()
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        after = source.stat()
        if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise RuntimeError("SOURCE_CHANGED")
        item = dict(row)
        if action == "delete":
            item["delete_mode"] = mode
            if mode == "quarantine" and (default_deleted or not item["dst_path"]):
                item["stored_dst_path"] = item["dst_path"]
                item["dst_path"] = raw_dst
        item["source_precondition"] = {"device": st.st_dev, "inode": st.st_ino, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest.hexdigest()}
        items.append(item)
    plan = {"database": str(db.resolve()), "database_id": database_id, "authorized_roots": sorted(set(roots)), "operation_roots": role_roots, "actions": items}
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    from backend.capacity import capacity_report
    return {"plan": plan, "plan_hash": hashlib.sha256(canonical).hexdigest(),
            "capacity": capacity_report(items, roots)}


def preview_apply(limit: int | None = None) -> dict:

    db_path = get_active_db()
    if not db_path:
        raise RuntimeError("NO_ACTIVE_DB")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    try:

        query = """
            SELECT
                a.action,
                COALESCE(f.delete_mode, 'quarantine') AS delete_mode,
                COUNT(*) as count
            FROM actions a
            JOIN files f ON f.id = a.file_id
            WHERE a.status = 'pending'
              AND f.bool_exists = 1
              AND f.lifecycle_state NOT IN ('applied','locked','error')
            GROUP BY a.action, delete_mode
        """

        rows = conn.execute(query).fetchall()

        summary = {
            "pending_actions": 0,
            "move": 0,
            "archive": 0,
            "delete_quarantine": 0,
            "delete_permanent": 0,
            "skip": 0,
        }

        for r in rows:
            action = r["action"]
            count = r["count"]
            mode = r["delete_mode"]

            summary["pending_actions"] += count

            if action == "delete":
                if mode == "permanent":
                    summary["delete_permanent"] += count
                else:
                    summary["delete_quarantine"] += count
            else:
                summary[action] += count

        if limit:
            summary["limit"] = limit

        return summary

    finally:
        conn.close()

import sqlite3
import hashlib
import json
import os
from pathlib import Path
from backend.active_db import get_active_db


def build_execution_plan(db_path, authorized_roots, limit=None):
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
    if limit is not None and limit <= 0:
        raise RuntimeError("INVALID_LIMIT")
    uri = db.as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(actions)")}
        required = {"id", "file_id", "action", "src_path", "dst_path", "status"}
        if not required <= cols:
            raise RuntimeError("INCOMPATIBLE_ACTION_SCHEMA")
        query = "SELECT id, file_id, action, src_path, dst_path FROM actions WHERE status='pending' ORDER BY id"
        rows = conn.execute(query + (" LIMIT ?" if limit else ""), (limit,) if limit else ()).fetchall()
    items = []
    destinations = set()
    for row in rows:
        source = Path(row["src_path"] or "")
        if not source.is_absolute() or source.resolve() != source or not source.is_file():
            raise RuntimeError("INVALID_SOURCE")
        if not any(source.is_relative_to(Path(root)) for root in roots):
            raise RuntimeError("SOURCE_OUTSIDE_AUTHORIZED_ROOTS")
        if row["action"] == "move":
            raw_dst = row["dst_path"]
            if not raw_dst:
                raise RuntimeError("INVALID_DESTINATION")
            dst = Path(raw_dst)
            if not dst.is_absolute() or ".." in dst.parts or dst.resolve() != dst:
                raise RuntimeError("INVALID_DESTINATION")
            if not any(dst.is_relative_to(Path(root)) and dst != Path(root) for root in roots):
                raise RuntimeError("DESTINATION_OUTSIDE_AUTHORIZED_ROOTS")
            if dst == source or dst.exists() or dst.is_symlink() or str(dst) in destinations:
                raise RuntimeError("DESTINATION_COLLISION")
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
        item["source_precondition"] = {"device": st.st_dev, "inode": st.st_ino, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest.hexdigest()}
        items.append(item)
    plan = {"database": str(db.resolve()), "authorized_roots": sorted(set(roots)), "actions": items}
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return {"plan": plan, "plan_hash": hashlib.sha256(canonical).hexdigest()}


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

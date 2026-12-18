import json
import sqlite3
import hashlib
from pathlib import Path
from typing import Dict, List, Any

from backend.reserved_paths import is_reserved
from backend.playlists.resolver import get_database_identity
from backend.export_layout import resolve_layout_path
from backend.export_conflicts import detect_conflicts
from backend.export_hashing import canonical_json, sha256_hex

# ---------------------------------------------------------
# Preset Loader
# ---------------------------------------------------------

def load_preset(preset_path: str) -> Dict[str, Any]:
    with open(preset_path, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------
# Database Helpers
# ---------------------------------------------------------

def connect_db(db_path: str) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("INVALID_DATABASE_PATH")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_export_candidates(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    """
    Fetch all files eligible for export.

    For 0.8.5 we keep it simple:
    - Active physical identity
    - Not marked for deletion
    - Not quarantined
    """

    rows = conn.execute("""
        SELECT
            id,
            original_path,
            artist,
            album,
            title,
            track,
            bitrate,
            size_bytes,
            sha256
        FROM files
        WHERE bool_exists = 1
          AND mark_delete = 0
          AND (quarantined_path IS NULL OR quarantined_path = '')
    """).fetchall()
    return [row for row in rows if row["original_path"] and not is_reserved(row["original_path"])]


# ---------------------------------------------------------
# Core Engine
# ---------------------------------------------------------

def build_preview(db_path: str, preset_path: str) -> Dict[str, Any]:
    preset = load_preset(preset_path)
    conn = connect_db(db_path)

    rows = fetch_export_candidates(conn)
    conn.close()

    target_root = Path(preset["target_root"])
    if not target_root.is_absolute() or target_root.resolve() != target_root:
        raise ValueError("INVALID_EXPORT_ROOT")
    layout_pattern = preset["layout"]["pattern"]

    items = []
    total_size = 0

    for row in rows:
        meta = dict(row)

        export_rel = resolve_layout_path(meta, layout_pattern)
        if export_rel.is_absolute() or ".." in export_rel.parts or not export_rel.parts:
            raise ValueError("INVALID_EXPORT_LAYOUT")
        export_abs = target_root / export_rel
        if is_reserved(export_abs):
            raise ValueError("RESERVED_EXPORT_DESTINATION")
        if export_abs.resolve() != export_abs:
            raise ValueError("EXPORT_SYMLINK_ESCAPE")

        size = meta.get("size_bytes") or 0
        total_size += size

        items.append({
            "file_id": meta["id"],
            "source": meta["original_path"],
            "destination": str(export_abs),
            "size_bytes": size,
            "sha256": meta["sha256"],
        })
        items.sort(
            key=lambda x: (
                x["destination"],
                x["source"],
                x["file_id"],
            )
        )

    # Detect conflicts AFTER building all items
    conflicts = detect_conflicts(items)

    summary = {
        "total_files": len(items),
        "total_size_bytes": total_size,
        "conflict_count": len(conflicts),
        "target_root": str(target_root),
        "preset_name": preset.get("name"),
    }

    preview_core = {
        "summary": summary,
        "items": items,
        "conflicts": conflicts,
    }

    # ---------- Deterministic fingerprint ----------
    fingerprint_bytes = canonical_json(preview_core)
    preview_hash = sha256_hex(fingerprint_bytes)

    preview_core["preview_hash"] = preview_hash

    return preview_core


def build_export_execution_plan(db_path, preset_path, authorized_roots):
    """Convert the existing export layout into a hash-bound COPY plan."""
    preset = load_preset(preset_path)
    filters = preset.get("filters") or {}
    supported_filter_defaults = {"exclude_mark_delete": True}
    for key, value in filters.items():
        if key in supported_filter_defaults and value == supported_filter_defaults[key]:
            continue
        if value not in (None, [], False, ""):
            raise RuntimeError("UNSUPPORTED_EXPORT_FILTER")
        if key == "exclude_mark_delete" and value is False:
            raise RuntimeError("UNSUPPORTED_EXPORT_FILTER")
    options = preset.get("options") or {}
    if any(value not in (None, False) for value in options.values()):
        raise RuntimeError("UNSUPPORTED_EXPORT_OPTION")
    preview = build_preview(db_path, preset_path)
    roots = [Path(value) for value in authorized_roots]
    if not roots or any(not root.is_absolute() or not root.is_dir() or root.resolve() != root for root in roots):
        raise RuntimeError("INVALID_AUTHORIZED_ROOT")
    target_root = Path(preview["summary"]["target_root"])
    if not any(target_root == root or target_root.is_relative_to(root) for root in roots):
        raise RuntimeError("EXPORT_ROOT_NOT_AUTHORIZED")
    if preview["conflicts"]:
        raise RuntimeError("EXPORT_DESTINATION_COLLISION")
    conn = connect_db(db_path)
    try:
        database_id = get_database_identity(conn)
        active_paths = {
            row[0] for row in conn.execute(
                "SELECT original_path FROM files WHERE bool_exists=1"
            )
        }
    finally:
        conn.close()

    actions = []
    for entry in preview["items"]:
        source = Path(entry["source"])
        destination = Path(entry["destination"])
        if not source.is_absolute() or source.resolve() != source or not source.is_file() or not any(source.is_relative_to(root) for root in roots):
            raise RuntimeError("INVALID_SOURCE")
        if not destination.is_relative_to(target_root) or destination == target_root or destination.resolve() != destination:
            raise RuntimeError("INVALID_EXPORT_DESTINATION")
        if destination.exists() or destination.is_symlink():
            raise RuntimeError("DESTINATION_COLLISION")
        if str(destination) in active_paths:
            raise RuntimeError("DESTINATION_IDENTITY_COLLISION")
        st = source.stat()
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        after = source.stat()
        if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise RuntimeError("SOURCE_CHANGED")
        actions.append({"id": -entry["file_id"], "file_id": entry["file_id"], "action": "copy", "src_path": str(source), "dst_path": str(destination), "source_precondition": {"device": st.st_dev, "inode": st.st_ino, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest.hexdigest()}})
    plan = {"database": str(Path(db_path).resolve()), "database_id": database_id, "authorized_roots": sorted({str(root) for root in roots}), "export_root": str(target_root), "actions": actions}
    from backend.capacity import capacity_report
    return {"plan": plan, "plan_hash": sha256_hex(canonical_json(plan)),
            "capacity": capacity_report(actions, roots)}



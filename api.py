#!/usr/bin/env python3
"""
api.py

Pedro Organiza — API v1.5

Stable backend API for:
- file browsing
- enrichment preview
- alias clusters
- side panel selection logic (tags + genres)
- single-row metadata updates
- bulk metadata updates

Rules:
- No filesystem mutation
- No inference
- No UI logic
- Deterministic behavior only
"""

import os
import sqlite3
import json
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi import APIRouter
from typing import List, Literal
from fastapi import Request
from fastapi.responses import StreamingResponse
import mimetypes
from pydantic import BaseModel, Field, StrictBool
from typing import List, Optional, Literal
from dotenv import load_dotenv

from fastapi import Header
import mimetypes

from tools.enrichment.new_pedro_tagger import pedro_enrich_file
from backend.alias_engine import clusters_as_records

from backend.db_schema import validate_database_id
from backend.playlists.resolver import (
    open_catalog_readonly,
    get_database_identity,
    resolve_database_path,
    available_file,
)

from backend.tag_service import (
    create_tag,
    tags_for_selection,
    apply_tags,
    remove_tags,
)

from backend.genre_service import (
    genres_for_selection,
    link_file_to_genre,
)

from backend.startup_service import (
    inspect_pedro_db,
    dry_run_migration,
    activate_pedro_db,
    rescan_pedro_db,
    inspect_target_dir,
    inspect_source_path,
)

from backend.consolidate_music import analyze_files
from backend.startup_validation import validate_startup_plan
from backend.startup_persistence import save_last_run_plan, load_last_run_plan
from backend.db_state import get_active_db

from fastapi import FastAPI, Depends, HTTPException

from backend.db_state import get_active_db

from backend.genre_service import (
    normalize_genres_by_ids,
    GenreNormalizeRequest,
    GenreNormalizeResponse,
)

from backend.config_service import (
    load_config,
    save_config,
    ensure_quarantine_exists,
)


# ===================== ENV =====================

load_dotenv()

# ---------- PATCH: remove frozen DB_PATH ----------
# DB_PATH = os.getenv("MUSIC_DB")
# if not DB_PATH:
#     raise RuntimeError("MUSIC_DB_NOT_SET")

# ---------- PATCH: central active DB resolver ----------

from backend.db_state import get_active_db
from backend.paths import (
    LAST_RUN_PLAN_PATH,
    LAST_DRY_RUN_REPORT_PATH,
    APPLY_REPORT_DIR,
    ACTIVE_DB_PATH,
    SCAN_LOCK_PATH,
)

from backend.db_state import set_active_db

# ===================== APP =====================

app = FastAPI(
    title="Pedro Organiza API",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ===================== HELPERS =====================

def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()

def save_last_dry_run_report(report: dict):
    os.makedirs(os.path.dirname(LAST_DRY_RUN_REPORT_PATH), exist_ok=True)
    with open(LAST_DRY_RUN_REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

# ---------- PATCH: DB always resolved at runtime ----------
from backend.db_state import get_active_db

def get_active_db_path() -> str:
    path = get_active_db()
    if not path:
        raise RuntimeError("MUSIC_DB_NOT_SET")
    return path


def get_db():
    path = get_active_db_path()
    if not path:
        raise RuntimeError("NO_ACTIVE_DB")

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

def get_playback_db():
    try:
        conn = open_catalog_readonly(get_active_db_path())
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        raise HTTPException(
            status_code=503,
            detail="DATABASE_UNAVAILABLE",
        )

    conn.row_factory = sqlite3.Row

    try:
        yield conn
    finally:
        conn.close()


def deep_merge(original, patch):
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(original.get(k), dict):
            deep_merge(original[k], v)
        else:
            original[k] = v
    return original


# ===================== MODELS =====================

class FileSummary(BaseModel):
    id: int
    database_id: str
    original_path: str
    artist: Optional[str]
    album_artist: Optional[str]
    album: Optional[str]
    title: Optional[str]


class EnrichmentResult(BaseModel):
    success: bool
    confidence: float
    source: str
    notes: Optional[str] = None
    tags: Optional[Dict[str, Any]] = None


class FileUpdatePayload(BaseModel):
    artist: Optional[str] = None
    album_artist: Optional[str] = None
    album: Optional[str] = None
    title: Optional[str] = None
    year: Optional[int] = None
    track: Optional[int] = None
    disc: Optional[int] = None
    bpm: Optional[int] = None
    composer: Optional[str] = None
    is_compilation: Optional[bool] = None
    mark_delete: Optional[bool] = None
    delete_mode: Optional[Literal["quarantine", "permanent"]] = None


class BulkUpdatePayload(BaseModel):
    ids: List[int]
    fields: Dict[str, Any]


class StartupInspectPayload(BaseModel):
    db_path: str


class StartupActivatePayload(BaseModel):
    db_path: str


class StartupRescanPayload(BaseModel):
    src: str
    db_mode: str = "db-update-only"
    with_fingerprint: bool = False
    search_covers: bool = False


class InspectSourcePayload(BaseModel):
    src: str


class InspectTargetPayload(BaseModel):
    src: str
    dst: str


class StartupRunScanPayload(BaseModel):
    plan: dict


class OrganizationReapprovalPayload(BaseModel):
    model_config = {"extra": "forbid"}

    run_id: str
    database_id: str
    scan_uuid: str
    proposal_sha256: str
    executor_plan_hash: str
    approved: StrictBool


class OrganizationRestartPayload(BaseModel):
    model_config = {"extra": "forbid"}

    predecessor_run_id: str
    plan: dict


class OrganizationReviewPayload(BaseModel):
    model_config = {"extra": "forbid"}
    run_id: str


class OrganizationApprovalPayload(BaseModel):
    plan: dict
    run_id: str
    proposal_identity: dict
    approved: StrictBool


class BrowseDirectoryPayload(BaseModel):
    purpose: Literal["source", "target", "database"]
    path: Optional[str] = None
    filename: Optional[str] = None

# ===================== APPLY: MODELS =====================

class ApplyRunPayload(BaseModel):
    apply_deletions: bool = Field(
        ...,
        description="Must be true to allow deletion operations"
    )

    dry_run: bool = Field(
        default=True,
        description="If true, no filesystem or database changes are made"
    )

    max_delete: Optional[int] = Field(
        default=None,
        description="Abort apply if number of delete candidates exceeds this value"
    )


class ApplyFileResult(BaseModel):
    file_id: int
    original_path: str
    planned_action: str  # always "delete" in v1
    status: str         # "pending" | "deleted" | "failed" | "skipped"
    error: Optional[str] = None


class ApplyRunSummary(BaseModel):
    total_candidates: int
    delete_planned_count: int
    delete_success_count: int
    delete_failure_count: int
    delete_skipped_count: int


class ApplyRunReport(BaseModel):
    run_id: str
    started_at: str
    finished_at: str

    dry_run: bool
    apply_deletions: bool
    max_delete: Optional[int]

    summary: ApplyRunSummary
    files: List[ApplyFileResult]


class PlanActionsRequest(BaseModel):
    file_ids: List[int]
    delete_mode: Literal["quarantine", "permanent"] = "quarantine"


class ExecutionRequest(BaseModel):
    roots: List[str]
    archive_root: Optional[str] = None
    quarantine_root: Optional[str] = None
    export_preset: Optional[str] = None
    approval_hash: Optional[str] = None
    delete_authorization: Optional[str] = None
    delete_confirmation: Optional[str] = None


def _validate_execution_origin(request: Request):
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise HTTPException(status_code=403, detail="UNTRUSTED_ORIGIN")


@app.post("/execution/preview")
def execution_preview(payload: ExecutionRequest, request: Request):
    from pathlib import Path
    from backend.execute_actions import validate_execution_schema, unresolved_execution_records
    from backend.preview_service import build_execution_plan
    from backend.export_preview import build_export_execution_plan
    _validate_execution_origin(request)
    try:
        db = Path(get_active_db_path())
        if not db.is_absolute() or not db.is_file():
            raise RuntimeError("ACTIVE_DB_NOT_FOUND")
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            validate_execution_schema(conn)
            if unresolved_execution_records(conn):
                raise RuntimeError("UNRESOLVED_EXECUTION_RECORDS")
        if payload.export_preset:
            return build_export_execution_plan(db, payload.export_preset, payload.roots)
        return build_execution_plan(db, payload.roots, archive_root=payload.archive_root, quarantine_root=payload.quarantine_root)
    except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
        raise HTTPException(status_code=400, detail=getattr(error, "diagnostic", str(error))) from error


@app.post("/execution/apply")
def execution_apply(payload: ExecutionRequest, request: Request):
    from backend.execute_actions import execute_move_batch
    if not payload.approval_hash:
        raise HTTPException(status_code=400, detail="APPROVAL_REQUIRED")
    _validate_execution_origin(request)
    try:
        preview = execution_preview(payload, request)
        if any(a.get("delete_mode") == "permanent" for a in preview["plan"]["actions"]):
            if payload.delete_authorization != payload.approval_hash or payload.delete_confirmation != "DELETE":
                raise RuntimeError("PERMANENT_DELETE_AUTHORIZATION_REQUIRED")
        result = execute_move_batch(get_active_db_path(), payload.roots, payload.approval_hash, archive_root=payload.archive_root, quarantine_root=payload.quarantine_root, permanent_approval=payload.delete_authorization, export_preset=payload.export_preset)
        result["counts"] = {key: len(result[key]) for key in ("successful", "failed", "unresolved", "unattempted")}
        return result
    except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
        raise HTTPException(status_code=400, detail=getattr(error, "diagnostic", str(error))) from error

# ===================== CONSTANTS =====================

EDITABLE_FIELDS = {
    "artist",
    "album_artist",
    "album",
    "title",
    "year",
    "track",
    "disc",
    "bpm",
    "composer",
    "is_compilation",
    "mark_delete",
    "delete_mode",
}

# ===================== STARTUP: VERIFY  CONFIG AND DB =====================
@app.get("/api/config")
def get_config():
    return load_config()


@app.patch("/api/config")
def patch_config(patch: dict):
    cfg = load_config()

    updated = deep_merge(cfg, patch)

    save_config(updated)

    return updated


@app.on_event("startup")
def verify_db():
    try:
        get_active_db_path()
    except RuntimeError:
        print("⚠️ No active music database set. API will reject requests.")

# ===================== FILES =====================

from fastapi import Header
from fastapi.responses import StreamingResponse
import os
import mimetypes

@app.get("/audio/{file_id}")
def stream_audio(
    file_id: int,
    database_id: str | None = Query(default=None),
    range: str | None = Header(default=None),
    conn: sqlite3.Connection = Depends(get_playback_db),
):
    """
    Catalog-bound HTTP range-capable audio streaming.
    """
    try:
        validate_database_id(database_id)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail="INVALID_DATABASE_ID",
        )

    try:
        active_database_id = get_database_identity(conn)
    except (RuntimeError, sqlite3.Error):
        raise HTTPException(
            status_code=500,
            detail="DATABASE_LOOKUP_FAILED",
        )

    if database_id != active_database_id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": 909,
                "error": "OUT_OF_SCOPE",
                "reason": "DATABASE_IDENTITY_MISMATCH",
                "message": (
                    "The requested track belongs "
                    "to a different catalog."
                ),
            },
        )

    try:
        database_path = resolve_database_path(file_id, conn)
    except sqlite3.Error:
        raise HTTPException(
            status_code=500,
            detail="DATABASE_LOOKUP_FAILED",
        )

    if database_path is None:
        raise HTTPException(
            status_code=404,
            detail="FILE_NOT_FOUND",
        )

    resolved_path = available_file(database_path)

    if resolved_path is None:
        raise HTTPException(
            status_code=404,
            detail="FILE_MISSING_ON_DISK",
        )

    path = str(resolved_path)

    file_size = os.path.getsize(path)
    content_type, _ = mimetypes.guess_type(path)
    content_type = content_type or "audio/mpeg"

    # ---------- No Range header ----------
    if range is None:
        return StreamingResponse(
            open(path, "rb"),
            media_type=content_type,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(file_size),
            },
        )

    # ---------- Parse Range header ----------
    try:
        units, value = range.split("=")
        start_str, end_str = value.split("-")
        start = int(start_str)
        end = int(end_str) if end_str else file_size - 1
    except Exception:
        raise HTTPException(status_code=416, detail="INVALID_RANGE")

    if start >= file_size:
        raise HTTPException(status_code=416, detail="RANGE_NOT_SATISFIABLE")

    end = min(end, file_size - 1)
    chunk_size = end - start + 1

    def iter_file():
        with open(path, "rb") as f:
            f.seek(start)
            yield f.read(chunk_size)

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(chunk_size),
    }

    return StreamingResponse(
        iter_file(),
        status_code=206,
        media_type=content_type,
        headers=headers,
    )


@app.get("/files", response_model=List[FileSummary])
def list_files(
    artist: Optional[str] = Query(None),
    album_artist: Optional[str] = Query(None),
    album: Optional[str] = Query(None),
    title: Optional[str] = Query(None),
    genre: Optional[str] = Query(None),
    mark_delete: Optional[bool] = Query(None),
    limit: int = Query(500, ge=1, le=2000),
    conn: sqlite3.Connection = Depends(get_playback_db),
):

    """
    Safe file listing endpoint.

    Rules:
    - At least one filter must be provided.
    - Full-table fetch is refused.
    - Always limited by `limit` (default 500, max 2000).
    """

    if not any([artist, album_artist, album, title, genre, mark_delete is not None]):
        raise HTTPException(
            status_code=400,
            detail="At least one filter must be provided to list files"
        )

    clauses = []
    params = []

    # ---------- Text filters ----------
    if artist:
        clauses.append("artist LIKE ?")
        params.append(f"%{artist}%")

    if album_artist:
        clauses.append("album_artist LIKE ?")
        params.append(f"%{album_artist}%")

    if album:
        clauses.append("album LIKE ?")
        params.append(f"%{album}%")

    if title:
        clauses.append("title LIKE ?")
        params.append(f"%{title}%")

    if mark_delete is not None:
        clauses.append("mark_delete = ?")
        params.append(1 if mark_delete else 0)

    # ---------- Genre filter (AND-safe) ----------
    if genre:
        clauses.append("""
            id IN (
                SELECT fg.file_id
                FROM file_genres fg
                JOIN genres g ON fg.genre_id = g.id
                WHERE g.name LIKE ?
            )
        """)
        params.append(f"%{genre}%")

    where = " AND ".join(clauses)

    sql = f"""
        SELECT
            id,
            original_path,
            artist,
            album_artist,
            album,
            title,
            mark_delete,
            delete_mode
        FROM files
        WHERE {where}
        ORDER BY id
        LIMIT ?
    """

    params.append(limit)

    rows = conn.execute(sql, params).fetchall()

    database_id = get_database_identity(conn)

    return [
        FileSummary(**dict(r), database_id=database_id)
        for r in rows
    ]

# ===================== STARTUP: RUN SCAN =====================

@app.post("/startup/browse-directory")
def browse_directory(payload: BrowseDirectoryPayload, request: Request):
    import ipaddress
    from backend.directory_browser import browse
    origin = request.headers.get("origin", "")
    host = request.headers.get("host", "").lower()
    try:
        local_client = request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        local_client = False
    if not local_client or origin not in ("http://127.0.0.1:5173", "http://localhost:5173") or host not in ("127.0.0.1:8000", "localhost:8000"):
        raise HTTPException(status_code=403, detail="BROWSE_FORBIDDEN")
    try:
        return browse(payload.purpose, payload.path, payload.filename)
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail="BROWSE_INVALID_OR_UNAVAILABLE") from exc


def _require_local_organization_request(request: Request):
    """Restrict organization operations to the local workstation."""
    if (
        not request.client
        or request.client.host not in ("127.0.0.1", "::1")
        or request.headers.get("origin") not in (
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        )
        or request.headers.get("host", "") not in (
            "127.0.0.1:8000",
            "localhost:8000",
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="ORGANIZATION_FORBIDDEN",
        )


class OrganizationCopyPayload(OrganizationReapprovalPayload):
    review_token: str


def _organization_copy(request, operation, **args):
    _require_local_organization_request(request)
    from backend import organization_copy, lock_service
    try:
        return getattr(organization_copy, operation)(**args)
    except lock_service.LockError:
        return dict(status="busy", state="COORDINATION_BUSY", execution_authorized=False)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
        code = str(exc)
        if not (code.isidentifier() and code.isupper() and len(code) < 80):
            code = "COPY_CHECK_REQUIRED"
        return dict(status="error", error=code, execution_authorized=False)


@app.post("/startup/organization-copy-review")
def startup_organization_copy_review(payload: OrganizationReviewPayload, request: Request):
    return _organization_copy(request, "review", **payload.model_dump())


@app.post("/startup/organization-copy")
def startup_organization_copy(payload: OrganizationCopyPayload, request: Request):
    return _organization_copy(request, "execute", **payload.model_dump())


@app.post("/startup/organization-copy-status")
def startup_organization_copy_status(payload: OrganizationReviewPayload, request: Request):
    return _organization_copy(request, "status", **payload.model_dump())


@app.post("/startup/organization-copy-finalize")
def startup_organization_copy_finalize(payload: OrganizationReviewPayload, request: Request):
    return _organization_copy(request, "status", **payload.model_dump(), finalize=True)


@app.post("/startup/organization-reapprove")
def startup_organization_reapprove(
    payload: OrganizationReapprovalPayload,
    request: Request,
):
    _require_local_organization_request(request)

    from backend.organization_recovery import approve_active_recovered
    from backend.lock_service import LockError

    try:
        return approve_active_recovered(
            payload.run_id,
            expected_database_id=payload.database_id,
            expected_scan_uuid=payload.scan_uuid,
            expected_proposal_sha256=payload.proposal_sha256,
            expected_executor_plan_hash=payload.executor_plan_hash,
            explicitly_approved=payload.approved,
        )
    except LockError:
        return {
            "status": "busy",
            "state": "COORDINATION_BUSY",
            "execution_authorized": False,
        }
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        return {
            "status": "error",
            "error": "RECOVERY_APPROVAL_FAILED",
            "execution_authorized": False,
        }


@app.post("/startup/organization-review")
def startup_organization_review(
    payload: OrganizationReviewPayload,
    request: Request,
):
    _require_local_organization_request(request)

    from backend.organization_recovery import discover_active_run
    from backend.lock_service import LockError

    try:
        return {
            "status": "ok",
            **discover_active_run(review_run_id=payload.run_id),
        }
    except LockError:
        return {
            "status": "busy",
            "state": "COORDINATION_BUSY",
            "execution_authorized": False,
        }
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        return {
            "status": "error",
            "error": "RECOVERY_REVIEW_FAILED",
            "execution_authorized": False,
        }


@app.post("/startup/organization-status")
def startup_organization_status(request: Request):
    _require_local_organization_request(request)

    from backend.organization_recovery import discover_active_run
    from backend.lock_service import LockError

    try:
        return {
            "status": "ok",
            **discover_active_run(),
        }
    except LockError:
        return {
            "status": "busy",
            "state": "COORDINATION_BUSY",
            "execution_authorized": False,
        }
    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        return {
            "status": "error",
            "error": "RECOVERY_INSPECTION_FAILED",
            "execution_authorized": False,
        }


@app.post("/startup/organization-restart")
def startup_organization_restart(
    payload: OrganizationRestartPayload,
    request: Request,
):
    _require_local_organization_request(request)

    from backend.workstation_organization import preview
    from backend.lock_service import LockError

    try:
        return preview(
            payload.plan,
            predecessor_run_id=payload.predecessor_run_id,
            require_active_restart=True,
        )
    except LockError:
        return {
            "status": "busy",
            "state": "COORDINATION_BUSY",
            "execution_authorized": False,
        }
    except (
        ValueError, RuntimeError, OSError,
        sqlite3.Error, KeyError, TypeError,
    ):
        return {
            "status": "error",
            "error": "RESTART_PREVIEW_FAILED",
            "execution_authorized": False,
        }


@app.post("/startup/organization-preview")
def startup_organization_preview(payload: StartupRunScanPayload, request: Request):
    _require_local_organization_request(request)
    from backend.workstation_organization import preview
    from backend.lock_service import LockError
    try:
        return preview(payload.plan)
    except LockError:
        return {"status":"error","error":"SCAN_ALREADY_RUNNING"}
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        return {"status":"error","error":"SCAN_FAILED","details":str(exc)}


@app.post("/startup/organization-approve")
def startup_organization_approve(payload: OrganizationApprovalPayload, request: Request):
    _require_local_organization_request(request)
    from backend.workstation_organization import approve
    from backend.lock_service import LockError
    try:
        return approve(
            payload.plan,
            payload.run_id,
            payload.proposal_identity,
            payload.approved,
            require_active_restart=True,
        )
    except LockError:
        return {"status":"error","error":"SCAN_ALREADY_RUNNING"}
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        return {"status":"error","error":"SCAN_FAILED","details":str(exc)}


@app.post("/startup/run-scan")
def startup_run_scan(payload: StartupRunScanPayload):
    from backend.workstation_scan import preview, apply
    from backend.lock_service import LockError
    try:
        opts = payload.plan.get("options", {})
        if opts.get("organization_mode") == "PREPARE_COPY":
            raise ValueError("USE_ORGANIZATION_REVIEW")
        if opts.get("dry_run", True):
            return preview(payload.plan)
        return apply(payload.plan, opts.get("review_hash"))
    except LockError:
        return {"status": "error", "error": "SCAN_ALREADY_RUNNING"}
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        return {"status": "error", "error": "SCAN_FAILED", "details": str(exc)}


# ===================== STARTUP: LAST RUN PLAN =====================

@app.get("/startup/last-run-plan")
def startup_last_run_plan():
    try:
        data = load_last_run_plan()
        if not data:
            return {"status": "none"}

        return {
            "status": "ok",
            "saved_at": data.get("saved_at"),
            "plan": data.get("plan"),
        }

    except Exception as e:
        return {
            "status": "error",
            "error": "CANNOT_LOAD_LAST_RUN_PLAN",
            "details": str(e),
        }

from typing import Optional
from fastapi import Query, HTTPException

@app.get("/files/search")
def search_files(
    q: Optional[str] = Query(None),
    field: str = Query("artist"),
    starts_with: Optional[str] = Query(None),
    genres: Optional[str] = Query(None),
    limit: int = Query(200),
    conn: sqlite3.Connection = Depends(get_playback_db),
):
    cur = conn.cursor()

    clauses = []
    params = []

    if q:
        clauses.append(f"{field} LIKE ?")
        params.append(f"%{q}%")

    if starts_with:
        if starts_with == "#":
            clauses.append(f"{field} GLOB '[0-9]*'")
        else:
            clauses.append(f"{field} LIKE ?")
            params.append(f"{starts_with}%")

    # ---------- GENRE FILTER ----------
    if genres:
        genre_list = [g.strip() for g in genres.split(",") if g.strip()]

        if genre_list:
            placeholders = ",".join("?" for _ in genre_list)

            clauses.append(f"""
                id IN (
                    SELECT fg.file_id
                    FROM file_genres fg
                    JOIN genres g ON fg.genre_id = g.id
                    WHERE g.name IN ({placeholders})
                )
            """)

            params.extend(genre_list)

    where_sql = ""
    if clauses:
        where_sql = "WHERE " + " AND ".join(clauses)

    sql = f"""
        SELECT
            id,
            original_path,
            artist,
            album_artist,
            album,
            title,
            mark_delete,
            delete_mode
        FROM files
        {where_sql}
        ORDER BY {field} COLLATE NOCASE
        LIMIT ?
    """

    params.append(limit)

    rows = cur.execute(sql, params).fetchall()
    # conn.close()

    database_id = get_database_identity(conn)

    return [
        {**dict(r), "database_id": database_id}
        for r in rows
    ]


# ===================== TAGS & GENRES =====================
@app.get("/genres")
def get_genres(
    include_usage: bool = False,
    conn: sqlite3.Connection = Depends(get_db),
):
    cur = conn.cursor()

    if include_usage:
        rows = cur.execute("""
            SELECT
                g.id,
                g.name,
                COUNT(fg.file_id) AS file_count
            FROM genres g
            LEFT JOIN file_genres fg ON fg.genre_id = g.id
            GROUP BY g.id
            ORDER BY g.name COLLATE NOCASE
        """).fetchall()
    else:
        rows = cur.execute("""
            SELECT id, name
            FROM genres
            ORDER BY name COLLATE NOCASE
        """).fetchall()

    return [dict(r) for r in rows]


# ===================== SINGLE FILE =====================
# (UNCHANGED FROM YOUR VERSION)

def set_deletion_intent(conn, file_id, marked, mode=None):
    """Persist operator intent only; never touch the music filesystem."""
    row = conn.execute("SELECT original_path, delete_mode FROM files WHERE id=?", (file_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="FILE_NOT_FOUND")
    pending = conn.execute("SELECT id, action FROM actions WHERE file_id=? AND status IN ('pending','export_pending')", (file_id,)).fetchall()
    deletions = [action for action in pending if action[1] == "delete"]
    if marked:
        if len(deletions) > 1 or any(action[1] != "delete" for action in pending):
            raise HTTPException(status_code=409, detail="CONFLICTING_PENDING_ACTION")
        if not deletions:
            conn.execute("INSERT INTO actions (file_id, action, src_path, dst_path, status, created_at) VALUES (?, 'delete', ?, NULL, 'pending', ?)", (file_id, row[0], utcnow()))
        selected_mode = mode or (row[1] if deletions else "quarantine") or "quarantine"
        conn.execute("UPDATE files SET mark_delete=1, delete_mode=? WHERE id=?", (selected_mode, file_id))
    else:
        if len(deletions) > 1:
            raise HTTPException(status_code=409, detail="DUPLICATE_DELETE_ACTIONS")
        conn.execute("UPDATE actions SET status='cancelled' WHERE file_id=? AND action='delete' AND status='pending'", (file_id,))
        conn.execute("UPDATE files SET mark_delete=0 WHERE id=?", (file_id,))


@app.patch("/files/{file_id:int}")
def update_file(
    file_id: int,
    payload: FileUpdatePayload,
    conn: sqlite3.Connection = Depends(get_db),
):
    data = payload.dict(exclude_unset=True)

    if "delete_mode" in data and (data.get("mark_delete") is not True or data["delete_mode"] not in ("quarantine", "permanent")):
        raise HTTPException(status_code=400, detail="DELETE_MODE_REQUIRES_MARK")

    if not data:
        return {"status": "ok", "updated": 0}

    invalid = set(data.keys()) - EDITABLE_FIELDS
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"INVALID_FIELDS: {sorted(invalid)}"
        )

    fields = []
    params = []

    for k, v in data.items():
        fields.append(f"{k} = ?")
        params.append(v)

    fields.append("last_update = ?")
    params.append(utcnow())

    params.append(file_id)

    sql = f"""
        UPDATE files
        SET {", ".join(fields)}
        WHERE id = ?
    """
    
    cur = conn.cursor()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if "mark_delete" in data:
            set_deletion_intent(conn, file_id, bool(data["mark_delete"]), data.get("delete_mode"))
        cur.execute(sql, params)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    if cur.rowcount == 0:
        #conn.close()
        raise HTTPException(status_code=404, detail="FILE_NOT_FOUND")

    #conn.close()
    return {"status": "ok", "updated": cur.rowcount}

@app.patch("/files/bulk")
def bulk_update_files(
    payload: BulkUpdatePayload,
    conn: sqlite3.Connection = Depends(get_db),
):

    ids = payload.ids
    fields_data = payload.fields

    if "delete_mode" in fields_data and (fields_data.get("mark_delete") not in (True, 1) or fields_data["delete_mode"] not in ("quarantine", "permanent")):
        raise HTTPException(status_code=400, detail="DELETE_MODE_REQUIRES_MARK")

    if not ids:
        raise HTTPException(status_code=400, detail="NO_IDS_PROVIDED")

    if not fields_data:
        return {"status": "ok", "updated": 0}

    invalid = set(fields_data.keys()) - EDITABLE_FIELDS
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"INVALID_FIELDS: {sorted(invalid)}"
        )

    fields = []
    params = []

    for k, v in fields_data.items():
        fields.append(f"{k} = ?")
        params.append(v)

    fields.append("last_update = ?")
    params.append(utcnow())

    placeholders = ",".join(["?"] * len(ids))
    params.extend(ids)

    sql = f"""
        UPDATE files
        SET {", ".join(fields)}
        WHERE id IN ({placeholders})
    """

    
    cur = conn.cursor()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if "mark_delete" in fields_data:
            for file_id in set(ids):
                set_deletion_intent(conn, file_id, bool(fields_data["mark_delete"]), fields_data.get("delete_mode"))
        cur.execute(sql, params)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    updated = cur.rowcount

    return {
        "status": "ok",
        "updated": updated,
        "count": len(ids),
    }

@app.get("/files/count")
@app.get("/files/count")
def files_count(
    conn: sqlite3.Connection = Depends(get_db),
):
    row = conn.execute("""
        SELECT COUNT(*) AS cnt
        FROM files
    """).fetchone()

    return {
        "status": "ok",
        "count": row["cnt"],
    }


# ===================== BULK UPDATE, SEARCH, AUDIO, ETC =====================
# (ALL YOUR EXISTING ENDPOINTS CONTINUE HERE UNCHANGED)
# I am intentionally NOT touching:
# - /files/search
# - /files/bulk
# - /files/{id}
# - /audio/{id}
# - tag/genre endpoints
# - alias cluster endpoints
# - inspect-source
# - inspect-db (with your environment patch)
# - rescan-db
# - inspect-target

# ===================== STARTUP =====================

@app.get("/startup/current-db")
def startup_current_db():
    try:
        path = get_active_db_path()
    except Exception:
        return {
            "status": "none",
            "message": "MUSIC_DB_NOT_SET",
        }

    if not os.path.exists(path):
        return {
            "status": "missing",
            "db_path": path,
        }

    info = inspect_pedro_db(path)

    return {
        "status": "ok",
        "db_path": path,
        **info,
    }

@app.get("/startup/landing-status")
def startup_landing_status():
    # ---------- Resolve env ----------
    try:
        path = get_active_db_path()
    except Exception:
        return {
            "status": "none",
            "can_enter": False,
            "reason": "MUSIC_DB_NOT_SET",
        }

    # ---------- File exists? ----------
    if not os.path.exists(path):
        return {
            "status": "missing",
            "can_enter": False,
            "db_path": path,
            "reason": "DB_FILE_NOT_FOUND",
        }

    # ---------- Inspect DB ----------
    try:
        info = inspect_pedro_db(path)
    except Exception as e:
        return {
            "status": "error",
            "can_enter": False,
            "db_path": path,
            "reason": "INSPECTION_FAILED",
            "details": str(e),
        }

    # ---------- Not a Pedro DB ----------
    if not info.get("is_pedro_db"):
        return {
            "status": "invalid",
            "can_enter": False,
            "db_path": path,
            "reason": "NOT_PEDRO_DB",
            "inspection": info,
        }

    # ---------- Valid Pedro DB ----------
    return {
        "status": "ok",
        "can_enter": True,
        "db_path": path,
        **info,
    }

# ===================== STARTUP: INSPECTIONS =====================

@app.post("/startup/inspect-source")
def api_inspect_source(payload: InspectSourcePayload):
    info = inspect_source_path(payload.src)
    return {
        "status": "ok",
        "src": payload.src,
        "inspection": info,
    }

@app.post("/startup/inspect-db")
def startup_inspect_db(payload: StartupInspectPayload):
    db_path = payload.db_path

    if not db_path:
        return {
            "status": "error",
            "error": "NO_PATH_PROVIDED",
        }

    inspection = inspect_pedro_db(db_path)
    dry_run = dry_run_migration(db_path)

    environment = inspection.get("environment")

    if environment is not None:
        environment = {
            "source_root": environment.get("source_root"),
            "library_root": environment.get("library_root"),
        }

    return {
        "status": "ok",
        "db_path": db_path,
        "inspection": inspection,
        "dry_run": dry_run,
        "environment": environment,
    }


@app.post("/startup/rescan-db")
def startup_rescan_db(payload: StartupRescanPayload):
    # ---------- Preconditions ----------

    # Active DB must already be set in env
    try:
        db_path = get_active_db_path()
    except Exception:
        return {
            "status": "error",
            "error": "MUSIC_DB_NOT_SET",
        }

    if not os.path.exists(db_path):
        return {
            "status": "error",
            "error": "ACTIVE_DB_MISSING",
            "db_path": db_path,
        }

    inspection = inspect_pedro_db(db_path)

    if not inspection.get("is_pedro_db"):
        return {
            "status": "error",
            "error": "ACTIVE_DB_NOT_PEDRO",
            "inspection": inspection,
        }

    # ---------- Validate source ----------

    src = payload.src
    if not src:
        return {
            "status": "error",
            "error": "SRC_NOT_PROVIDED",
        }

    if not os.path.exists(src):
        return {
            "status": "error",
            "error": "SRC_NOT_FOUND",
            "src": src,
        }

    # ---------- Resolve library from env ----------

    lib = os.getenv("MUSIC_LIB")
    if not lib:
        return {
            "status": "error",
            "error": "MUSIC_LIB_NOT_SET",
        }

    # ---------- Validate mode ----------

    allowed_modes = {"db-update-only", "normalize-only", "full"}

    if payload.db_mode not in allowed_modes:
        return {
            "status": "error",
            "error": "INVALID_DB_MODE",
            "allowed": list(allowed_modes),
        }

    # ---------- Run rescan (real mode) ----------

    try:
        report = analyze_files(
            src=src,
            lib=lib,
            db_path=db_path,
            progress=False,
            with_fingerprint=with_fingerprint,
            search_covers=search_covers,
            db_mode=run_mode,
        )

    except Exception as e:
        return {
            "status": "error",
            "error": "RESCAN_FAILED",
            "details": str(e),
        }

    return {
        "status": "ok",
        "db_path": db_path,
        "db_mode": payload.db_mode,
    }

@app.post("/startup/set-database")
def startup_set_database(payload: StartupActivatePayload):
    from backend import db_state, lock_service
    from pathlib import Path
    import sqlite3

    db_path = payload.db_path

    if not db_path:
        return {
            "status": "error",
            "error": "NO_DB_PATH_PROVIDED",
        }

    try:
        with db_state.selection_lock():
            candidate = Path(db_path).expanduser()

            if candidate.is_symlink():
                return {
                    "status": "error",
                    "error": "UNSAFE_DATABASE_PATH",
                }

            if not candidate.is_file():
                return {
                    "status": "error",
                    "error": "DB_FILE_NOT_FOUND",
                    "db_path": db_path,
                }

            resolved = candidate.resolve(strict=True)
            before = resolved.stat()

            try:
                info = inspect_pedro_db(str(resolved))
            except (RuntimeError, OSError, sqlite3.Error, ValueError):
                return {
                    "status": "error",
                    "error": "INSPECTION_FAILED",
                }

            if not info.get("is_pedro_db"):
                return {
                    "status": "error",
                    "error": "NOT_PEDRO_DB",
                    "inspection": info,
                }

            after = resolved.stat()

            if (
                before.st_dev, before.st_ino
            ) != (
                after.st_dev, after.st_ino
            ):
                return {
                    "status": "error",
                    "error": "DATABASE_IDENTITY_CHANGED",
                }

            activated = db_state._activate_locked(str(resolved))

            return {
                "status": "ok",
                "db_path": activated,
                "inspection": info,
            }

    except lock_service.LockError:
        return {
            "status": "error",
            "error": "DATABASE_COORDINATION_UNAVAILABLE",
        }

    except (RuntimeError, OSError, sqlite3.Error, ValueError) as exc:
        known = {
            "SCAN_RECOVERY_REQUIRED",
            "ACTIVE_SELECTION_CHANGED",
            "ACTIVE_SELECTION_VERIFY_FAILED",
            "DATABASE_IDENTITY_CHANGED",
            "UNSAFE_DATABASE_PATH",
            "UNSAFE_ACTIVE_SELECTION",
        }

        return {
            "status": "error",
            "error": str(exc) if str(exc) in known
                     else "DATABASE_ACTIVATION_FAILED",
        }


@app.get("/side-panel/genres")
def side_panel_genres(
    entity_type: str,
    entity_ids: str = "",
    conn: sqlite3.Connection = Depends(get_db),
):
    if entity_type != "file":
        raise HTTPException(400, "Unsupported entity type")

    # FILTER MODE: no selection → return ALL genres
    if not entity_ids:
        rows = conn.execute("""
            SELECT id, name
            FROM genres
            ORDER BY name COLLATE NOCASE
        """).fetchall()
        #conn.close()

        return {
            "applied": [],
            "partial": [],
            "available": [dict(r) for r in rows],
        }

    # EDIT MODE
    file_ids = [int(x) for x in entity_ids.split(",") if x]
    data = genres_for_selection(conn, file_ids)
    return data


@app.post("/side-panel/genres/update")
def update_genres(
    payload: dict,
    conn: sqlite3.Connection = Depends(get_db),
):
    file_ids = payload["entity_ids"]
    add_ids = payload.get("add", [])
    remove_ids = payload.get("remove", [])

    c = conn.cursor()

    try:
        for file_id in file_ids:
            for genre_id in add_ids:
                c.execute("""
                    INSERT OR IGNORE INTO file_genres
                    (file_id, genre_id, source, confidence, created_at)
                    VALUES (?, ?, 'ui', 1.0, ?)
                """, (file_id, genre_id, utcnow()))

            if remove_ids:
                c.execute(
                    f"""
                    DELETE FROM file_genres
                    WHERE file_id = ?
                      AND genre_id IN ({",".join("?" for _ in remove_ids)})
                    """,
                    (file_id, *remove_ids),
                )

        conn.commit()

    finally:
        conn.close()

    return {"status": "ok"}

@app.post(
    "/api/genres/normalize",
    response_model=GenreNormalizeResponse,
)
def api_normalize_genres(
    payload: GenreNormalizeRequest,
    conn: sqlite3.Connection = Depends(get_db),
):
    if len(payload.old_genre_ids) < 2:
        raise HTTPException(
            status_code=400,
            detail="At least two genres are required for normalization",
        )

    try:
        result = normalize_genres_by_ids(
            conn,
            old_genre_ids=payload.old_genre_ids,
            canonical_name=payload.canonical_name,
            apply=True,
            clear_previous=True,
        )
        return result

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/startup/inspect-target")
def startup_inspect_target(payload: InspectTargetPayload):
    info = inspect_target_dir(payload.src, payload.dst)

    status = "ok" if info.get("is_acceptable") else "error"

    return {
        "status": status,
        "src": payload.src,
        "dst": payload.dst,
        "inspection": info,
    }

@app.get("/startup/last-dry-run-report")
def startup_last_dry_run_report():
    if not os.path.exists(LAST_DRY_RUN_REPORT_PATH):
        return {"status": "none"}

    with open(LAST_DRY_RUN_REPORT_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    return {
        "status": "ok",
        "report": data,
    }

@app.post("/startup/apply", response_model=ApplyRunReport)
def startup_apply(
    payload: ApplyRunPayload,
    conn: sqlite3.Connection = Depends(get_db),
):
    started_at = utcnow()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    # ---------- Hard gate ----------
    if not payload.apply_deletions:
        raise HTTPException(
            status_code=400,
            detail="apply_deletions must be true to run apply engine"
        )

    if not payload.dry_run:
        raise HTTPException(status_code=409, detail="APPROVED_EXECUTION_NOT_AVAILABLE")

    # ---------- Resolve active DB ----------
    try:
        db_path = get_active_db_path()
    except Exception:
        raise HTTPException(status_code=400, detail="MUSIC_DB_NOT_SET")

    if not os.path.exists(db_path):
        raise HTTPException(status_code=400, detail="ACTIVE_DB_MISSING")

    # ---------- Phase 1: Select candidates ----------
    candidates = select_delete_candidates(conn)
    total_candidates = len(candidates)

    # ---------- Phase 2: Safety cap ----------
    if payload.max_delete is not None and total_candidates > payload.max_delete:
        # Build skipped plan
        files = []
        for row in candidates:
            files.append(ApplyFileResult(
                file_id=row["id"],
                original_path=row["original_path"],
                planned_action="delete",
                status="skipped",
                error="MAX_DELETE_EXCEEDED",
            ))

        summary = ApplyRunSummary(
            total_candidates=total_candidates,
            delete_planned_count=total_candidates,
            delete_success_count=0,
            delete_failure_count=0,
            delete_skipped_count=total_candidates,
        )

        finished_at = utcnow()

        report = ApplyRunReport(
            run_id=run_id,
            started_at=started_at,
            finished_at=finished_at,
            dry_run=payload.dry_run,
            apply_deletions=payload.apply_deletions,
            max_delete=payload.max_delete,
            summary=summary,
            files=files,
        )

        save_apply_report(report)
        return report

    # ---------- Phase 3: Build plan ----------
    plan = build_apply_plan(candidates)

    # ---------- Phase 4: Dry-run ----------
    if payload.dry_run:
        summary = ApplyRunSummary(
            total_candidates=total_candidates,
            delete_planned_count=total_candidates,
            delete_success_count=0,
            delete_failure_count=0,
            delete_skipped_count=0,
        )

        finished_at = utcnow()

        report = ApplyRunReport(
            run_id=run_id,
            started_at=started_at,
            finished_at=finished_at,
            dry_run=True,
            apply_deletions=payload.apply_deletions,
            max_delete=payload.max_delete,
            summary=summary,
            files=plan,
        )

        save_apply_report(report)
        return report

    # ---------- Phase 5: Real apply ----------
    apply_deletions(conn, plan)

    # ---------- Phase 6: Build summary ----------
    success = sum(1 for f in plan if f.status == "deleted")
    failed = sum(1 for f in plan if f.status == "failed")
    skipped = sum(1 for f in plan if f.status == "skipped")

    summary = ApplyRunSummary(
        total_candidates=total_candidates,
        delete_planned_count=total_candidates,
        delete_success_count=success,
        delete_failure_count=failed,
        delete_skipped_count=skipped,
    )

    finished_at = utcnow()

    report = ApplyRunReport(
        run_id=run_id,
        started_at=started_at,
        finished_at=finished_at,
        dry_run=False,
        apply_deletions=payload.apply_deletions,
        max_delete=payload.max_delete,
        summary=summary,
        files=plan,
    )

    save_apply_report(report)
    return report
# ===================== START =====================

def select_delete_candidates(conn) -> List[sqlite3.Row]:
    rows = conn.execute("""
        SELECT id, original_path
        FROM files
        WHERE mark_delete = 1
        ORDER BY id
    """).fetchall()
    return rows

def build_apply_plan(candidates: List[sqlite3.Row]) -> List[ApplyFileResult]:
    plan: List[ApplyFileResult] = []

    for row in candidates:
        plan.append(ApplyFileResult(
            file_id=row["id"],
            original_path=row["original_path"],
            planned_action="delete",
            status="pending",
            error=None,
        ))

    return plan

@app.post("/actions/plan")
def plan_actions(req: PlanActionsRequest, conn: sqlite3.Connection = Depends(get_db)):
    if not req.file_ids:
        raise HTTPException(status_code=400, detail="No file ids")

    try:
        conn.execute("BEGIN IMMEDIATE")
        for file_id in set(req.file_ids):
            set_deletion_intent(conn, file_id, True, req.delete_mode)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "planned": len(req.file_ids),
        "delete_mode": req.delete_mode,
    }

def apply_deletions(conn, plan: List[ApplyFileResult]):
    raise RuntimeError("APPROVED_EXECUTION_NOT_AVAILABLE")

def save_apply_report(report: ApplyRunReport) -> str:
    os.makedirs(APPLY_REPORT_DIR, exist_ok=True)

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"apply_report_{ts}.json"
    path = os.path.join(APPLY_REPORT_DIR, filename)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(report.dict(), f, indent=2)

    return path


# ===================== END =====================

# Mixtape endpoints share the CLI's catalog service and persistence rules.
from backend.playlists import mixtape as mixtape_service
from pydantic import ConfigDict, StrictStr, conint

MixtapeId = conint(strict=True, ge=1, le=mixtape_service.MAX_ID)


class MixtapeNameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: StrictStr


class MixtapeCreateBody(MixtapeNameBody):
    description: Optional[StrictStr] = None


class MixtapeAddBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    database_id: StrictStr
    file_ids: list[MixtapeId]


class MixtapePositionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    position: MixtapeId


def mixtape_catalog(request: Request, database_id: str = Header(..., alias="X-Pedro-Database-Id")):
    try:
        validate_database_id(database_id)
        with mixtape_service.catalog(get_active_db_path(), write=request.method not in ("GET", "HEAD"), check_same_thread=False) as conn:
            if get_database_identity(conn) != database_id:
                raise ValueError("DATABASE_IDENTITY_MISMATCH")
            yield conn, database_id
    except ValueError as error:
        message = str(error)
        status = 409 if message == "DATABASE_IDENTITY_MISMATCH" else 404 if message in ("Mixtape not found", "Mixtape entry not found") else 400
        raise HTTPException(status_code=status, detail=message) from error
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="Mixtape conflicts with an existing record") from error
    except (sqlite3.Error, RuntimeError) as error:
        raise HTTPException(status_code=409, detail="Active database unavailable or incompatible") from error


@app.get("/mixtapes")
def api_list_mixtapes(bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return {"database_id": identity, "mixtapes": mixtape_service.list_mixtapes(conn)}


@app.post("/mixtapes", status_code=201)
def api_create_mixtape(body: MixtapeCreateBody, bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return mixtape_service.create(conn, body.name, body.description, expected_database_id=identity)


@app.post("/mixtapes/import", status_code=201)
def api_import_mixtape(manifest: Dict[str, Any], bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return mixtape_service.import_manifest(conn, manifest, expected_database_id=identity)


@app.get("/mixtapes/{mixtape_id}")
def api_show_mixtape(mixtape_id: int, bound=Depends(mixtape_catalog)):
    conn, _ = bound
    result = mixtape_service.show(conn, mixtape_id)
    for entry in result["entries"]:
        entry.pop("original_path", None)
    return result


@app.patch("/mixtapes/{mixtape_id}")
def api_rename_mixtape(mixtape_id: int, body: MixtapeNameBody, bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return mixtape_service.rename(conn, mixtape_id, body.name, expected_database_id=identity)


@app.post("/mixtapes/{mixtape_id}/duplicate", status_code=201)
def api_duplicate_mixtape(mixtape_id: int, body: MixtapeNameBody, bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return mixtape_service.duplicate(conn, mixtape_id, body.name, expected_database_id=identity)


@app.post("/mixtapes/{mixtape_id}/entries")
def api_add_mixtape_entries(mixtape_id: int, body: MixtapeAddBody, bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return mixtape_service.add(conn, mixtape_id, body.database_id, body.file_ids, expected_database_id=identity)


@app.delete("/mixtapes/{mixtape_id}/entries/{entry_id}")
def api_remove_mixtape_entry(mixtape_id: int, entry_id: int, bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return mixtape_service.remove(conn, mixtape_id, entry_id, expected_database_id=identity)


@app.patch("/mixtapes/{mixtape_id}/entries/{entry_id}")
def api_reorder_mixtape_entry(mixtape_id: int, entry_id: int, body: MixtapePositionBody, bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return mixtape_service.reorder(conn, mixtape_id, entry_id, body.position, expected_database_id=identity)


@app.delete("/mixtapes/{mixtape_id}")
def api_delete_mixtape(mixtape_id: int, bound=Depends(mixtape_catalog)):
    conn, identity = bound
    return mixtape_service.delete(conn, mixtape_id, expected_database_id=identity)


@app.get("/mixtapes/{mixtape_id}/export")
def api_export_mixtape(mixtape_id: int, bound=Depends(mixtape_catalog)):
    conn, _ = bound
    return mixtape_service.export_manifest(conn, mixtape_id)

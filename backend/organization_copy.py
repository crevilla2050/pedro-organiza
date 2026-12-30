"""Explicit, one-shot Copy of a verified workstation run. No queue promotion."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile
import time

from backend import db_state, organization_local, scan_receipt
from backend.db_schema import validate_database_id
from backend.dennis_bridge import DennisCLI
from backend.fs_atomic import rename_noreplace
from backend.organization_history import _private_dir, _write_new, _read_file, _json, _sync_dir
from backend.organization_recovery import _organization_locks, _inspect_locked
from backend.paths import BASE_CONFIG_DIR
from backend.playlists.resolver import open_catalog_readonly

# A restart invalidates outstanding browser reviews. Never reload authority from disk.
_reviews = {}
_FIELDS = ("run_id", "database_id", "scan_uuid", "proposal_sha256", "executor_plan_hash")


def _require(condition, message="COPY_REVIEW_CHANGED"):
    if not condition:
        raise ValueError(message)


def _identity(path):
    info = path.lstat()
    _require(path.is_absolute() and path.resolve(strict=True) == path)
    return info.st_dev, info.st_ino


def _context(run_id):
    validate_database_id(run_id)
    scan_receipt.require_clear()
    active = db_state.get_active_db()
    _require(active, "NO_ACTIVE_CATALOG")
    db = Path(active)
    identity = _identity(db)
    with closing(open_catalog_readonly(active)) as conn:
        row = conn.execute("""
            SELECT e.source_root,e.library_root,r.database_id,r.scan_uuid,
                   r.proposal_sha256,r.before_dex_identity
            FROM organization_runs r JOIN pedro_environment e
              ON e.database_id=r.database_id AND e.last_scan_uuid=r.scan_uuid
            WHERE e.id=1 AND r.run_uuid=?
        """, (run_id,)).fetchone()
    _require(row and all(row), "CATALOG_CHANGED")
    source, target, catalog, scan, digest, before = row
    evidence = organization_local.read_verified(BASE_CONFIG_DIR, run_id)
    _require((evidence["database"], evidence["database_id"], evidence["scan_uuid"],
              evidence["proposal_sha256"]) == (active, catalog, scan, digest))
    run = _private_dir(_private_dir(Path(BASE_CONFIG_DIR)/"organization-history") / run_id)
    roots = [source, target]
    return db, roots, evidence, run, before, (identity, *map(_identity, map(Path, roots)))


def _review_locked(run_id):
    db, roots, evidence, folder, _, identities = _context(run_id)
    _require(not os.path.lexists(folder/"after.dex"), "COPY_ALREADY_RECORDED")
    with closing(open_catalog_readonly(str(db))) as conn:
        _require(not conn.execute("""
            SELECT 1 FROM execution_journal j WHERE j.state IN ('intent','unresolved')
                OR j.action_id IN (SELECT action_id FROM organization_operations WHERE run_uuid=?)
            LIMIT 1
        """, (run_id,)).fetchone(), "EXECUTION_RECOVERY_REQUIRED")
    result = _inspect_locked(BASE_CONFIG_DIR, db, run_id, source_root=roots[0],
                             destination_root=roots[1], revalidate=True)
    _require(result["state"] == "BINDING_REVERIFIED")
    actions = result["plan"]["actions"]
    _require(actions and all(a["action"] == "copy" for a in actions))
    _require(all(result[k] == evidence[k] for k in _FIELDS))
    _require(_context(run_id)[-1] == identities)
    return result, (str(db), identities, tuple(result[k] for k in _FIELDS)), roots, folder


def review(run_id):
    with _organization_locks():
        result, binding, _, _ = _review_locked(run_id)
        token = secrets.token_urlsafe(32)
        _reviews.clear()
        _reviews[token] = (time.monotonic() + 900, binding)
        return dict(result, status="ok", review_token=token)


def execute(run_id, *, approved, review_token, **expected):
    from backend.execute_actions import execute_bound_copy
    _require(approved is True, "EXPLICIT_COPY_REQUIRED")
    with _organization_locks():
        challenge = _reviews.pop(review_token, None)
        _require(challenge and challenge[0] > time.monotonic(), "COPY_REVIEW_EXPIRED")
        result, binding, roots, folder = _review_locked(run_id)
        _require(binding == challenge[1] and expected == {k: result[k] for k in _FIELDS[1:]})
        # Audit only. A lost response is resolved from the journal, never by replay.
        receipt = {k: result[k] for k in _FIELDS}
        receipt.update(schema="pedro.organization.copy-approval.v1",
                       operation_count=result["operation_count"], approved_at_ns=time.time_ns(),
                       operation="copy", overwrite=False, execution_authorized=False)
        _write_new(folder/("copy-approval-" + secrets.token_hex(16) + ".json"), _json(receipt))
        _sync_dir(folder)
        execute_bound_copy(binding[0], roots, result["executor_plan_hash"], result["plan"])
        return _status_locked(run_id, finalize=True)


def _digest_file(path):
    _require(path.resolve(strict=True) == path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        first = os.fstat(stream.fileno())
        _require(stat.S_ISREG(first.st_mode))
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = path.lstat()
        _require(os.path.samestat(first, after) and first.st_ctime_ns == after.st_ctime_ns)
        return digest, first.st_size


def _after(folder, payload, finalize):
    dex = folder / "after.dex"
    exists = os.path.lexists(dex)
    if not exists and not finalize:
        return False
    data = _json(payload)
    dennis = DennisCLI()
    with tempfile.TemporaryDirectory(dir=folder, prefix=".after-") as tmp:
        job = Path(tmp)
        artifact = dex if exists else job / "after.dex"
        if exists:
            _require(stat.S_ISREG(dex.lstat().st_mode))
        else:
            _write_new(job/"inventory.json", data)
            packed = dennis.pack(job/"inventory.json", artifact)
        extracted = dennis.extract(artifact, job/"checked.json")
        _require(extracted["raw_sha256"] == hashlib.sha256(data).hexdigest()
                 and _read_file(job/"checked.json") == data, "AFTER_DEX_MISMATCH")
        if not exists:
            _require(packed["identity"] == extracted["identity"])
            with artifact.open("rb") as f:
                os.fchmod(f.fileno(), 0o400)
                os.fsync(f.fileno())
            fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                rename_noreplace(fd, str(artifact.relative_to(folder)), fd, dex.name)
                os.fsync(fd)
            finally:
                os.close(fd)
    return True


def _status_locked(run_id, finalize=False):
    db, roots, evidence, folder, before, _ = _context(run_id)
    with closing(open_catalog_readonly(str(db))) as conn:
        rows = conn.execute("""
            SELECT o.operation_uuid,o.ordinal,a.id,a.src_path,a.dst_path,a.status,
                   j.id,j.state,j.plan_hash,j.source,j.destination,j.source_precondition,
                   j.operation,j.updated_at
            FROM organization_operations o JOIN actions a ON a.id=o.action_id
            LEFT JOIN execution_journal j ON j.action_id=a.id
            WHERE o.run_uuid=? AND a.action='copy' ORDER BY o.ordinal
        """, (run_id,)).fetchall()
    _require(len(rows) == evidence["operation_count"] and rows)
    copied = 0
    entries = []
    for index, row in enumerate(rows):
        op, ordinal, action, src, dst, status, journal, state, digest, source, target, raw, kind, stamp = row
        _require(ordinal == index)
        if journal is None:
            _require(status == "binding_pending")
            continue
        _require((digest, source, target, kind) == (evidence["executor_plan_hash"], src, dst, "copy"))
        if state != "success":
            continue
        _require(status == "applied")
        facts = json.loads(raw)
        entries.append(dict(operation_uuid=op, action_id=action, journal_id=journal,
                            source=str(Path(src).relative_to(roots[0])),
                            destination=str(Path(dst).relative_to(roots[1])),
                            sha256=facts["sha256"], size=facts["size"], completed_at=stamp))
        copied += 1
    response = dict(status="ok", run_id=run_id, copied=copied, total=len(rows),
                    execution_authorized=False)
    if copied != len(rows):
        state = "COPY_INCOMPLETE" if any(r[6] is not None for r in rows) else "COPY_NOT_STARTED"
        return dict(response, state=state)
    payload = {k: evidence[k] for k in _FIELDS}
    payload.update(schema="pedro.organization.after.v1", before_dex_identity=before,
                   operations=entries, execution_authorized=False)
    if finalize and not os.path.lexists(folder/"after.dex"):
        for entry in entries:
            for root, field in zip(roots, ("source", "destination")):
                _require(_digest_file(Path(root)/entry[field]) == (entry["sha256"], entry["size"]),
                         "COPY_CONTENT_CHANGED")
    if not _after(folder, payload, finalize):
        return dict(response, state="COPY_EVIDENCE_PENDING")
    return dict(response, state="COPY_COMPLETE", after_dex="after.dex")


def status(run_id, *, finalize=False):
    with _organization_locks():
        return _status_locked(run_id, finalize)

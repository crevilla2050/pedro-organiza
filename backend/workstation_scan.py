"""Read-only review and explicitly approved catalog-only ingestion."""
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path

from backend import scan_receipt
from backend.consolidate_music import SUPPORTED_EXTS, analyze_files, sha256_file
from backend.lock_service import acquire_lock, release_lock
from backend.playlists.resolver import open_catalog_readonly, get_database_identity
from backend.reserved_paths import is_reserved, walk_library
from backend.startup_validation import validate_startup_plan


def _snapshot(plan):
    scan_receipt.require_clear()
    validate_startup_plan(plan)
    options = plan.get('options', {})
    organization_mode = options.get('organization_mode')
    if organization_mode is not None and organization_mode not in ('CATALOG_ONLY','PREPARE_COPY'):
        raise ValueError('ORGANIZATION_MODE_UNAVAILABLE')
    if options.get('operationMode') not in (None, 'catalog_only') or options.get('onCollision') is not None or options.get('writeTags') not in (None, 'none') or options.get('stopOnError'):
        raise ValueError('UNSUPPORTED_ORGANIZATION_OPTION')
    db = Path(plan['database']['db_path']).expanduser().absolute()
    src = Path(plan['paths']['source']).expanduser().resolve(strict=True)
    target = src if organization_mode == 'CATALOG_ONLY' else Path(plan['paths']['target']).expanduser().resolve(strict=True)
    if not src.is_dir() or not target.is_dir() or is_reserved(src):
        raise ValueError('INVALID_SOURCE_OR_TARGET')
    if not db.parent.is_dir() or db.is_symlink():
        raise ValueError('INVALID_DATABASE_PATH')
    mode = plan['database']['mode']
    active_paths = set()
    database_state = None
    if mode == 'new':
        if db.exists(): raise ValueError('DATABASE_ALREADY_EXISTS')
        identity = None
    else:
        conn = open_catalog_readonly(str(db))
        try:
            conn.execute('BEGIN')
            identity = get_database_identity(conn)
            if options.get('organization_mode') == 'CATALOG_ONLY':
                active_paths = {row[0] for row in conn.execute('SELECT original_path FROM files WHERE bool_exists=1')}
            if organization_mode in ("CATALOG_ONLY", "PREPARE_COPY"):
                database_state = hashlib.sha256(
                    conn.serialize()
                ).hexdigest()
            roots = [r[0] for r in conn.execute('SELECT root_path FROM libraries')]
            if any(Path(root).resolve() != src for root in roots):
                raise ValueError('MULTIPLE_SOURCE_ROOTS_UNSUPPORTED')
        finally:
            conn.close()
    rows = []
    for path in walk_library(src, strict=True):
        if path.suffix.lower() not in SUPPORTED_EXTS or is_reserved(path):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError('UNSAFE_SOURCE_FILE')
        before = path.stat()
        digest = sha256_file(path)
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('SOURCE_CHANGED')
        rows.append({'path': str(path), 'size': after.st_size, 'mtime_ns': after.st_mtime_ns,
                     'inode': after.st_ino, 'device': after.st_dev, 'ctime_ns': after.st_ctime_ns, 'sha256': digest})
    rows.sort(key=lambda row: row['path'])
    payload = {'database':str(db), 'database_identity':identity, 'mode':mode, 'source':str(src), 'target':str(target), 'files':rows,
               'with_fingerprint':bool(plan['options'].get('with_fingerprint',False))}
    if organization_mode in ('CATALOG_ONLY','PREPARE_COPY'):
        payload['organization_mode'] = organization_mode
        payload['database_state'] = database_state
        payload['options'] = {k: v for k, v in options.items() if k not in ('dry_run', 'review_hash')}
        payload['layout'] = plan.get('layout', {})
    token = hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
    duplicate_count = len(rows)-len({r['sha256'] for r in rows})
    report = {'recordings':len(rows), 'duplicate_candidates':duplicate_count, 'files':[r['path'] for r in rows]}
    if organization_mode == 'CATALOG_ONLY':
        report.update({'catalog_create': sum(row['path'] not in active_paths for row in rows),
                       'catalog_update': sum(row['path'] in active_paths for row in rows),
                       'copy': 0, 'move': 0, 'skip': 0, 'rename': 0, 'collisions': 0,
                       'directories': 0, 'metadata_writes': 0, 'storage_required': 0})
    return payload, token, report


def preview(plan):
    lock = acquire_lock('workstation-scan')
    try:
        _, token, report = _snapshot(plan)
        return {'status':'ok','mode':'dry-run','review_hash':token,'report':report}
    finally: release_lock(lock)


def apply(plan, review_hash):
    if not isinstance(review_hash,str) or len(review_hash)!=64: raise ValueError('REVIEW_REQUIRED')
    lock = acquire_lock('workstation-scan')
    temp = None
    try:
        snapshot, current, report = _snapshot(plan)
        if current != review_hash: raise ValueError('REVIEW_CHANGED')
        db = Path(snapshot['database'])
        if snapshot['mode'] == 'new':
            fd, name = tempfile.mkstemp(prefix='.pedro-scan-',suffix='.sqlite',dir=db.parent)
            os.close(fd); temp = Path(name); scan_db = temp
        else: scan_db = db
        def revalidate():
            if _snapshot(plan)[1] != current: raise ValueError('SOURCE_CHANGED_DURING_SCAN')
        expected = {row['path']: row for row in snapshot['files']}
        def prepare(conn, scan_uuid):
            nonlocal receipt
            scan_receipt.prepare(conn, scan_uuid, scan_db, db, current)
            receipt = scan_uuid
        receipt = None
        analyze_files(src=snapshot['source'],lib=snapshot['target'],db_path=str(scan_db),progress=False,
                      with_fingerprint=snapshot['with_fingerprint'],search_covers=False,db_mode='full',create_actions=False,
                      precommit_check=revalidate, approved_files=[Path(row['path']) for row in snapshot['files']],
                      reviewed_rows=expected, prepare_receipt=prepare)
        scan_receipt.finish(receipt, workstation_locked=True)
        return {'status':'ok','mode':'real','db_path':str(db),'report':report}
    finally:
        # Retain the staging file as recovery evidence, including on failure.
        release_lock(lock)

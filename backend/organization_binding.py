"""Transaction-only organization bindings. Does not authorize file execution.

This internal component is not connected to public endpoints. Binding actions
remain non-executable until a separately reviewed executor integration exists.
"""
import hashlib
import hmac
import json
import os
import sqlite3
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from backend import lock_service
from backend.db_schema import validate_database_id, validate_schema
from backend.organization_history import HistoryError, _digest, _json, _validate_proposal, _uuid, verify_root_binding
from backend.reserved_paths import is_reserved


class BindingError(ValueError):
    pass


def _root(value):
    path = Path(value)
    if not path.is_absolute() or not path.is_dir() or path.resolve(strict=True) != path or is_reserved(path):
        raise BindingError('INVALID_ROOT')
    return path


def _load_before(dennis, artifact, approved_identity, expected_dex_identity):
    try:
        _digest(expected_dex_identity)
        with tempfile.TemporaryDirectory(prefix='pedro-binding-') as temp:
            directory = Path(temp)
            extracted = directory/'before.json'
            result = dennis.extract(artifact, extracted)
            if not hmac.compare_digest(str(result.get('identity','')), expected_dex_identity):
                raise BindingError('BEFORE_IDENTITY_MISMATCH')
            raw = extracted.read_bytes()
            if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), result.get('raw_sha256','')):
                raise BindingError('BEFORE_PAYLOAD_MISMATCH')
            envelope = json.loads(raw)
            if envelope.get('schema') != 'pedro.organization.before.v1':
                raise BindingError('INVALID_BEFORE')
            proposal = envelope['proposal']; _validate_proposal(proposal)
            path = directory/'proposal.json'; path.write_bytes(_json(proposal))
            actual = dennis.validate(path)['plan_identity']
            if (actual != approved_identity or envelope.get('proposal_identity') != actual or
                envelope.get('approval') != {'kind':'local_explicit','approved_proposal_identity':actual} or
                envelope.get('run_id') != proposal['metadata']['run_id']):
                raise BindingError('APPROVAL_MISMATCH')
            if actual.get('profile') != 'legacy-json-v1':
                raise BindingError('UNSUPPORTED_PLAN_IDENTITY')
            _digest(actual['sha256'])
            return proposal, actual
    except BindingError:
        raise
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise BindingError('INVALID_BEFORE') from exc


def _project(proposal, source_root, destination_root, verify_source=True):
    source_root, destination_root = _root(source_root), _root(destination_root)
    if source_root == destination_root or source_root.is_relative_to(destination_root) or destination_root.is_relative_to(source_root):
        raise BindingError('OVERLAPPING_ROOTS')
    items=[]
    for op in proposal['operations']:
        source=source_root/op['source'][len('source/'):]
        destination=destination_root/op['destination'][len('destination/'):]
        if (source.resolve(strict=True) != source or destination.resolve(strict=False) != destination or
            not source.is_relative_to(source_root) or not destination.is_relative_to(destination_root) or
            is_reserved(source) or is_reserved(destination) or os.path.lexists(destination)):
            raise BindingError('PATH_PRECONDITION_CHANGED')
        approved=op['preconditions'][0]
        if verify_source:
            fd=os.open(source,os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                before=os.fstat(fd)
                expected=approved['physical_identity']
                if 'source_ctime_ns' not in op['metadata']:
                    raise BindingError('SOURCE_CTIME_REQUIRED')
                if not stat.S_ISREG(before.st_mode) or (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(expected['device'],expected['inode'],approved['size'],op['metadata']['source_mtime_ns'],op['metadata']['source_ctime_ns']):
                    raise BindingError('SOURCE_PRECONDITION_CHANGED')
                digest=hashlib.sha256()
                while True:
                    chunk=os.read(fd,1024*1024)
                    if not chunk:break
                    digest.update(chunk)
                after=os.fstat(fd)
                if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns) or not hmac.compare_digest(digest.hexdigest(),approved['sha256']):
                    raise BindingError('SOURCE_PRECONDITION_CHANGED')
            finally:os.close(fd)
        items.append((op, str(source), str(destination)))
    return items


def bind_in_ingestion(conn, *, scan_uuid, before_dex, proposal_identity, before_dex_identity,
                      explicitly_approved, source_root, destination_root, ingested_paths, dennis):
    """Bind reviewed operations inside the caller's still-uncommitted ingestion.

    The caller must hold workstation-scan then apply locks and own rollback and
    scan-receipt publication. This function never commits or grants execution.
    """
    lock_service.require_owned('workstation-scan'); lock_service.require_owned('apply')
    if not conn.in_transaction or conn.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise BindingError('INGESTION_TRANSACTION_REQUIRED')
    validate_schema(conn)
    validate_database_id(scan_uuid)
    if explicitly_approved is not True:
        raise BindingError('EXPLICIT_APPROVAL_REQUIRED')
    proposal, identity = _load_before(dennis,before_dex,proposal_identity,before_dex_identity)
    run = proposal['metadata']['run_id']; _uuid(run)
    catalog = conn.execute('SELECT database_id FROM pedro_environment WHERE id=1').fetchone()
    if not catalog:
        raise BindingError('CATALOG_IDENTITY_MISSING')
    database_id=validate_database_id(catalog[0])
    original=proposal['metadata']['original_catalog_id']
    if original is not None and original != database_id:
        raise BindingError('CATALOG_IDENTITY_CHANGED')
    try:
        verify_root_binding(proposal['metadata'].get('root_binding'),source_root,destination_root)
    except (HistoryError,OSError,ValueError) as exc:
        raise BindingError('ROOT_BINDING_MISMATCH') from exc
    items=_project(proposal,source_root,destination_root)
    if not isinstance(ingested_paths,(list,tuple)) or len(ingested_paths)!=len(items) or set(ingested_paths)!={source for _,source,_ in items}:
        raise BindingError('INVENTORY_MISMATCH')
    if conn.execute("SELECT 1 FROM actions WHERE status IN ('pending','binding_pending','export_pending') LIMIT 1").fetchone():
        raise BindingError('UNRELATED_PENDING_ACTIONS')
    conn.execute('SAVEPOINT organization_binding')
    try:
        conn.execute('INSERT INTO organization_runs(run_uuid,database_id,scan_uuid,proposal_profile,proposal_sha256,before_dex_identity) VALUES (?,?,?,?,?,?)',
                     (run,database_id,scan_uuid,identity['profile'],identity['sha256'],before_dex_identity))
        now=datetime.now(timezone.utc).isoformat()
        for ordinal,(op,source,destination) in enumerate(items):
            fields=['id','sha256','size_bytes']+list(op['metadata']['recording'])
            row=conn.execute('SELECT '+','.join(fields)+' FROM files WHERE original_path=? AND bool_exists=1',(source,)).fetchall()
            if len(row)!=1 or row[0][1]!=op['preconditions'][0]['sha256'] or row[0][2]!=op['preconditions'][0]['size']:
                raise BindingError('INGESTED_FILE_MISMATCH')
            if any(row[0][3+i]!=value for i,value in enumerate(op['metadata']['recording'].values())):
                raise BindingError('INGESTED_METADATA_MISMATCH')
            action=conn.execute("INSERT INTO actions(file_id,action,src_path,dst_path,status,created_at) VALUES (?,?,?,?, 'binding_pending',?)",(row[0][0],op['type'].lower(),source,destination,now)).lastrowid
            conn.execute('INSERT INTO organization_operations(operation_uuid,run_uuid,ordinal,action_id) VALUES (?,?,?,?)',(op['id'],run,ordinal,action))
        conn.execute('RELEASE organization_binding')
    except BaseException:
        conn.execute('ROLLBACK TO organization_binding'); conn.execute('RELEASE organization_binding')
        raise
    return {'run_uuid':run,'database_id':database_id,'scan_uuid':scan_uuid,'operation_count':len(items),'execution_authorized':False}


def inspect_binding(conn, *, run_uuid, before_dex, source_root, destination_root, dennis):
    """Reconcile persisted evidence; never grant execution or change state."""
    _uuid(run_uuid)
    validate_schema(conn)
    row=conn.execute('SELECT database_id,scan_uuid,proposal_profile,proposal_sha256,before_dex_identity FROM organization_runs WHERE run_uuid=?',(run_uuid,)).fetchone()
    if not row:
        raise BindingError('BINDING_NOT_FOUND')
    database_id,scan_uuid,profile,digest,dex_identity=row
    catalog=conn.execute('SELECT database_id FROM pedro_environment WHERE id=1').fetchone()
    if not catalog or catalog[0]!=database_id:
        raise BindingError('CATALOG_IDENTITY_CHANGED')
    validate_database_id(scan_uuid)
    conflict=conn.execute("""SELECT 1 FROM actions a WHERE a.status IN ('pending','export_pending') OR
        (a.status='binding_pending' AND NOT EXISTS (SELECT 1 FROM organization_operations o WHERE o.action_id=a.id AND o.run_uuid=?)) LIMIT 1""",(run_uuid,)).fetchone()
    if conflict:
        raise BindingError('UNRELATED_PENDING_ACTIONS')
    identity={'profile':profile,'sha256':digest}
    proposal,_=_load_before(dennis,before_dex,identity,dex_identity)
    if proposal['metadata']['run_id']!=run_uuid:
        raise BindingError('APPROVAL_MISMATCH')
    try:
        verify_root_binding(proposal['metadata'].get('root_binding'),source_root,destination_root)
    except (HistoryError,OSError,ValueError) as exc:
        raise BindingError('ROOT_BINDING_MISMATCH') from exc
    items=_project(proposal,source_root,destination_root)
    rows=conn.execute('''SELECT o.operation_uuid,o.ordinal,a.id,a.action,a.src_path,a.dst_path,a.status,f.id,f.original_path,f.bool_exists,f.sha256,f.size_bytes
        FROM organization_operations o JOIN actions a ON a.id=o.action_id JOIN files f ON f.id=a.file_id
        WHERE o.run_uuid=? ORDER BY o.ordinal''',(run_uuid,)).fetchall()
    if len(rows)!=len(items) or conn.execute('SELECT count(*) FROM organization_operations WHERE run_uuid=?',(run_uuid,)).fetchone()[0]!=len(items):
        raise BindingError('MAPPING_INCOMPLETE')
    for ordinal,((op,source,destination),row) in enumerate(zip(items,rows)):
        if (row[0],row[1],row[3],row[4],row[5],row[6],row[8],row[9],row[10],row[11]) != (op['id'],ordinal,op['type'].lower(),source,destination,'binding_pending',source,1,op['preconditions'][0]['sha256'],op['preconditions'][0]['size']):
            raise BindingError('MAPPING_CHANGED_OR_REPLAYED')
        metadata=op['metadata']['recording']
        if metadata:
            current=conn.execute('SELECT '+','.join(metadata)+' FROM files WHERE id=?',(row[7],)).fetchone()
            if not current or any(current[i]!=value for i,value in enumerate(metadata.values())):
                raise BindingError('INGESTED_METADATA_CHANGED')
    return {'run_uuid':run_uuid,'database_id':database_id,'scan_uuid':scan_uuid,'operation_count':len(items),'execution_authorized':False}

"""Classify and perform journaled recovery and authorized backup purges."""
import json
import os
import sqlite3
import stat
from pathlib import Path

from backend.execute_actions import open_authorized_parent, _digest_fd
from backend.playlists.resolver import get_database_identity
from backend.db_schema import validate_database_id


def classify_inverse(db_path, roots, inverse):
    metadata = inverse.get('metadata', {})
    original = metadata.get('original_metadata', {})
    if inverse.get('schema') != 'dennis.generic.plan.v1' or metadata.get('operation') != 'invert':
        raise ValueError('UNSUPPORTED_INVERSE')
    if original.get('database') != str(Path(db_path).resolve()) or sorted(original.get('authorized_roots', [])) != sorted(map(str, roots)):
        raise ValueError('INVERSE_SCOPE_MISMATCH')
    try:
        database_id = validate_database_id(original.get('database_id'))
    except ValueError as exc:
        raise ValueError('INVALID_DATABASE_IDENTITY') from exc
    plan_hash = original.get('pedro_plan_hash')
    if not isinstance(plan_hash, str) or len(plan_hash) != 64:
        raise ValueError('INVALID_PEDRO_PLAN_IDENTITY')
    result = {'schema': 'pedro.recovery.report.v1', 'plan_hash': plan_hash, 'operations': [],
              'irreversible': metadata.get('irreversible_operations', [])}
    with sqlite3.connect(Path(db_path).as_uri() + '?mode=ro', uri=True) as conn:
        if get_database_identity(conn) != database_id:
            raise ValueError('DATABASE_IDENTITY_MISMATCH')
        for operation in inverse['operations']:
            action_id = operation.get('metadata', {}).get('pedro_action_id')
            rows = conn.execute("SELECT state, destination, details FROM execution_journal WHERE plan_hash=? AND action_id=? AND operation != 'recovery' ORDER BY id", (plan_hash, action_id)).fetchall()
            status, reason = 'unattempted', None
            pending_recovery = conn.execute("SELECT 1 FROM execution_journal WHERE plan_hash=? AND action_id=? AND operation IN ('recovery', 'purge_backup') AND state IN ('intent', 'unresolved') LIMIT 1", (plan_hash, action_id)).fetchone()
            if pending_recovery:
                status, reason = 'unresolved', 'interrupted recovery or purge'
            elif len(rows) > 1:
                status, reason = 'unresolved', 'multiple journal records'
            elif rows:
                state, destination, raw = rows[0]
                if state == 'failure':
                    status = 'failed'
                elif state != 'success':
                    status, reason = 'unresolved', 'interrupted execution'
                elif raw and json.loads(raw).get('recovered_by'):
                    status = 'already_recovered'
                elif destination != operation.get('source'):
                    status, reason = 'unresolved', 'journal destination mismatch'
                else:
                    try:
                        identity = (json.loads(raw) if raw else {}).get('destination_identity')
                        if not isinstance(identity, dict):
                            raise ValueError('destination identity unavailable')
                        parent, name = open_authorized_parent(destination, roots)
                        try:
                            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
                            try:
                                st = os.fstat(fd)
                                actual = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                                expected = tuple(identity[x] for x in ('device', 'inode', 'size', 'mtime_ns'))
                                if not stat.S_ISREG(st.st_mode) or actual != expected or _digest_fd(fd) != identity['sha256']:
                                    raise ValueError('destination changed')
                                status = 'applied'
                            finally:
                                os.close(fd)
                        finally:
                            os.close(parent)
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        status, reason = 'unresolved', str(exc)
            result['operations'].append({'id': operation['id'], 'status': status, 'reason': reason})
    return result


def recover_inverse(db_path, roots, inverse, approved_plan_hash):
    """Recover verified operations under Pedro's cooperative exclusive lock.

    Interrupted recovery intents remain unresolved for manual reconciliation.
    """
    from backend import execute_actions as engine
    from backend.lock_service import acquire_lock, release_lock
    import uuid

    plan_hash = inverse.get('metadata', {}).get('original_metadata', {}).get('pedro_plan_hash')
    if not isinstance(approved_plan_hash, str) or approved_plan_hash != plan_hash:
        raise ValueError('RECOVERY_APPROVAL_REQUIRED')
    lock = acquire_lock('apply')
    try:
        report = classify_inverse(db_path, roots, inverse)
        from backend.capacity import capacity_report
        capacity_items = []
        with sqlite3.connect(Path(db_path).as_uri() + '?mode=ro', uri=True) as conn:
            for operation, entry in zip(inverse['operations'], report['operations']):
                if entry['status'] != 'applied' or operation.get('type') != 'MOVE':
                    continue
                row = conn.execute("SELECT details FROM execution_journal WHERE plan_hash=? AND action_id=? AND state='success' AND operation != 'recovery'", (plan_hash, operation['metadata']['pedro_action_id'])).fetchone()
                if row and row[0]:
                    identity = json.loads(row[0]).get('destination_identity')
                    if identity:
                        capacity_items.append({'action': 'move', 'dst_path': operation['destination'], 'source_precondition': identity})
        report['capacity'] = capacity_report(capacity_items, roots, enforce=True)
        for position, (op, entry) in enumerate(zip(inverse['operations'], report['operations'])):
            if entry['status'] != 'applied':
                if entry['status'] == 'unresolved':
                    for later in report['operations'][position + 1:]:
                        if later['status'] == 'applied':
                            later['status'], later['reason'] = 'blocked', 'earlier operation unresolved'
                    break
                continue
            try:
                _recover_one(db_path, roots, plan_hash, op, engine, uuid, inverse['metadata']['original_metadata']['database_id'])
                entry['status'] = 'recovered'
            except (OSError, RuntimeError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
                from backend.capacity import CapacityError
                entry['status'], entry['reason'] = 'unresolved', exc.diagnostic if isinstance(exc, CapacityError) else str(exc)
                for later in report['operations'][position + 1:]:
                    if later['status'] == 'applied':
                        later['status'], later['reason'] = 'blocked', 'earlier operation unresolved'
                break
        return report
    finally:
        release_lock(lock)


def _recover_one(db_path, roots, plan_hash, operation, engine, uuid, database_id):
    action_id = operation['metadata']['pedro_action_id']
    with sqlite3.connect(Path(db_path).as_uri() + '?mode=rw', uri=True) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA synchronous=FULL')
        engine.validate_execution_schema(conn)
        if get_database_identity(conn) != database_id:
            raise RuntimeError('DATABASE_IDENTITY_MISMATCH')
        if engine.unresolved_execution_records(conn):
            raise RuntimeError('UNRESOLVED_EXECUTION_RECORDS')
        row = conn.execute("SELECT id, operation, source, destination, details FROM execution_journal WHERE plan_hash=? AND action_id=? AND state='success' AND operation != 'recovery'", (plan_hash, action_id)).fetchall()
        if len(row) != 1:
            raise RuntimeError('ORIGINAL_JOURNAL_AMBIGUOUS')
        original_id, kind, original_source, original_dest, raw = row[0]
        details = json.loads(raw or '{}')
        identity = details.get('destination_identity')
        previous = details.get('previous_file_state')
        if not isinstance(identity, dict) or not isinstance(previous, dict):
            raise RuntimeError('OWNERSHIP_EVIDENCE_MISSING')
        if details.get('recovered_by'):
            raise RuntimeError('ALREADY_RECOVERED')
        if operation.get('source') != original_dest or (kind != 'copy' and operation.get('destination') != original_source):
            raise RuntimeError('INVERSE_JOURNAL_MISMATCH')
        if (kind == 'copy' and operation['type'] != 'DELETE') or (kind != 'copy' and (kind not in ('move', 'archive', 'quarantine') or operation['type'] != 'MOVE')):
            raise RuntimeError('UNSUPPORTED_RECOVERY_OPERATION')
        action = conn.execute("SELECT file_id, status, action, src_path, dst_path FROM actions WHERE id=?", (action_id,)).fetchone()
        if not action or action[1] != 'applied' or action[3:] != (original_source, original_dest):
            raise RuntimeError('ACTION_PRECONDITION_CHANGED')
        file_id = action[0]
        file_state = conn.execute('SELECT original_path, bool_exists FROM files WHERE id=?', (file_id,)).fetchone()
        expected_path = original_source if kind == 'copy' else original_dest
        if file_state != (expected_path, 1) or previous['original_path'] != original_source:
            raise RuntimeError('FILE_PRECONDITION_CHANGED')
        if kind == 'copy':
            original_raw = conn.execute('SELECT source_precondition FROM execution_journal WHERE id=?', (original_id,)).fetchone()[0]
            original_identity = json.loads(original_raw)
            original_parent, original_name = engine.open_authorized_parent(original_source, roots)
            try:
                original_fd = os.open(original_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=original_parent)
                try:
                    original_st = os.fstat(original_fd)
                    actual = (original_st.st_dev, original_st.st_ino, original_st.st_size, original_st.st_mtime_ns)
                    expected_original = tuple(original_identity[key] for key in ('device', 'inode', 'size', 'mtime_ns'))
                    if not stat.S_ISREG(original_st.st_mode) or actual != expected_original or engine._digest_fd(original_fd) != original_identity['sha256']:
                        raise RuntimeError('ORIGINAL_COPY_SOURCE_CHANGED')
                finally:
                    os.close(original_fd)
            finally:
                os.close(original_parent)
        parent, name = engine.open_authorized_parent(original_dest, roots)
        dstparent = None
        fd = None
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            st = os.fstat(fd)
            expected = tuple(identity[key] for key in ('device', 'inode', 'size', 'mtime_ns'))
            if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != expected or engine._digest_fd(fd) != identity['sha256']:
                raise RuntimeError('DESTINATION_IDENTITY_CHANGED')
            if kind != 'copy':
                dstparent, dstname = engine.open_authorized_parent(original_source, roots)
                if conn.execute('SELECT 1 FROM files WHERE original_path=? AND bool_exists=1 AND id != ?', (original_source, file_id)).fetchone():
                    raise RuntimeError('DESTINATION_IDENTITY_COLLISION')
                try:
                    os.stat(dstname, dir_fd=dstparent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise RuntimeError('DESTINATION_COLLISION')
            from backend.capacity import capacity_report
            capacity_item = {'action': 'move', 'dst_path': original_source, 'source_precondition': identity}
            if kind != 'copy':
                capacity_report([capacity_item], roots, enforce=True)
            recovery_details = {'original_journal_id': original_id}
            if kind != 'copy' and st.st_dev != os.fstat(dstparent).st_dev:
                recovery_details['temporary_path'] = str(Path(original_source).parent / ('.pedro-recover-' + uuid.uuid4().hex))
            recovery_item = {'id': action_id, 'action': 'recovery', 'src_path': original_dest,
                             'dst_path': original_source if kind != 'copy' else None,
                             'source_precondition': identity}
            recovery_id = engine.record_execution_intent(conn, plan_hash, recovery_item, json.dumps(recovery_details))
            engine._verify_parent_path(original_dest, roots, parent)
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != expected or engine._digest_fd(fd) != identity['sha256']:
                raise RuntimeError('DESTINATION_IDENTITY_CHANGED')
            if kind == 'copy':
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
            else:
                engine._verify_parent_path(original_source, roots, dstparent)
                if st.st_dev == os.fstat(dstparent).st_dev:
                    engine._rename_noreplace(parent, name, dstparent, dstname)
                else:
                    from backend.capacity import CapacityError
                    try:
                        capacity_report([capacity_item], roots, enforce=True)
                    except CapacityError as exc:
                        engine.record_execution_outcome(conn, recovery_id, 'failure', json.dumps(exc.diagnostic))
                        raise
                    engine._copy_across(fd, parent, name, dstparent, dstname,
                        Path(recovery_details['temporary_path']).name, identity,
                        {'src_path': original_dest, 'dst_path': original_source}, roots)
                os.fsync(parent)
                os.fsync(dstparent)
                out = os.open(dstname, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dstparent)
                try:
                    if engine._digest_fd(out) != identity['sha256'] or os.fstat(out).st_size != identity['size']:
                        raise RuntimeError('RECOVERY_POSTCONDITION_FAILED')
                finally:
                    os.close(out)
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise RuntimeError('RECOVERY_POSTCONDITION_FAILED')
            details['recovered_by'] = recovery_id
            with conn:
                if kind != 'copy':
                    changed = conn.execute('UPDATE files SET original_path=?, lifecycle_state=?, last_update=?, bool_exists=? WHERE id=? AND original_path=? AND bool_exists=1', (previous['original_path'], previous['lifecycle_state'], previous['last_update'], previous['bool_exists'], file_id, original_dest))
                    if changed.rowcount != 1:
                        raise RuntimeError('RECOVERY_RECONCILIATION_FAILED')
                changed = conn.execute("UPDATE actions SET status='recovered' WHERE id=? AND status='applied'", (action_id,))
                original = conn.execute("UPDATE execution_journal SET details=? WHERE id=? AND state='success'", (json.dumps(details, sort_keys=True), original_id))
                recovered = conn.execute("UPDATE execution_journal SET state='success', updated_at=? WHERE id=? AND state='intent'", (engine.utcnow(), recovery_id))
                if changed.rowcount != 1 or original.rowcount != 1 or recovered.rowcount != 1:
                    raise RuntimeError('RECOVERY_RECONCILIATION_FAILED')
        finally:
            if fd is not None:
                os.close(fd)
            if dstparent is not None:
                os.close(dstparent)
            os.close(parent)


def purge_backups(db_path, roots, plan_hash):
    """Permanently remove verified backups after explicit batch authorization."""
    from backend import execute_actions as engine
    from backend.lock_service import acquire_lock, release_lock
    lock = acquire_lock('apply')
    report = {'purged': [], 'unresolved': []}
    try:
        with sqlite3.connect(Path(db_path).as_uri() + '?mode=rw', uri=True) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA synchronous=FULL')
            engine.validate_execution_schema(conn)
            if engine.unresolved_execution_records(conn):
                raise RuntimeError('UNRESOLVED_EXECUTION_RECORDS')
            rows = conn.execute("SELECT j.action_id, j.destination, j.details, a.file_id FROM execution_journal j JOIN actions a ON a.id=j.action_id WHERE j.plan_hash=? AND j.operation='quarantine' AND j.state='success' AND a.action='delete' AND a.status='applied' ORDER BY j.id", (plan_hash,)).fetchall()
            for action_id, destination, raw, file_id in rows:
                parent = fd = None
                try:
                    details = json.loads(raw or '{}')
                    identity = details['destination_identity']
                    if details.get('recovered_by'):
                        continue
                    if conn.execute('SELECT original_path, bool_exists FROM files WHERE id=?', (file_id,)).fetchone() != (destination, 1):
                        raise RuntimeError('FILE_PRECONDITION_CHANGED')
                    parent, name = engine.open_authorized_parent(destination, roots)
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
                    st = os.fstat(fd)
                    expected = tuple(identity[k] for k in ('device', 'inode', 'size', 'mtime_ns'))
                    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != expected or engine._digest_fd(fd) != identity['sha256']:
                        raise RuntimeError('BACKUP_IDENTITY_CHANGED')
                    item = {'id': action_id, 'action': 'purge_backup', 'src_path': destination,
                            'dst_path': None, 'source_precondition': identity}
                    journal_id = engine.record_execution_intent(conn, plan_hash, item)
                    engine._verify_parent_path(destination, roots, parent)
                    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != expected or engine._digest_fd(fd) != identity['sha256']:
                        raise RuntimeError('BACKUP_IDENTITY_CHANGED')
                    os.unlink(name, dir_fd=parent)
                    os.fsync(parent)
                    with conn:
                        f = conn.execute('UPDATE files SET bool_exists=0, last_update=? WHERE id=? AND original_path=? AND bool_exists=1', (engine.utcnow(), file_id, destination))
                        j = conn.execute("UPDATE execution_journal SET state='success', updated_at=? WHERE id=? AND state='intent'", (engine.utcnow(), journal_id))
                        if f.rowcount != 1 or j.rowcount != 1:
                            raise RuntimeError('PURGE_RECONCILIATION_FAILED')
                    report['purged'].append(action_id)
                except (OSError, RuntimeError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
                    report['unresolved'].append({'action_id': action_id, 'error': str(exc)})
                    break
                finally:
                    if fd is not None:
                        os.close(fd)
                    if parent is not None:
                        os.close(parent)
        return report
    finally:
        release_lock(lock)

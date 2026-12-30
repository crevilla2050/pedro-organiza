"""Private, non-authorizing preparation of reviewed organization history.

This is not connected to execution. A DEX proves content integrity, not user
identity or permission to execute. Interrupted runs are retained for review.
"""
import hashlib
import hmac
import json
import os
import re
import stat
import uuid
from pathlib import Path, PurePosixPath

from backend.fs_atomic import rename_noreplace


class HistoryError(ValueError):
    pass


def _uuid(value):
    try:
        parsed = uuid.UUID(value)
        if str(parsed) != value:
            raise ValueError()
        return parsed
    except (TypeError, ValueError, AttributeError):
        raise HistoryError('INVALID_UUID') from None


def _relative(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or '\\' in value or '\x00' in value:
        raise HistoryError('INVALID_RELATIVE_PATH')
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in ('', '.', '..') for p in value.split('/')) or str(path) != value:
        raise HistoryError('INVALID_RELATIVE_PATH')
    return value


def _digest(value):
    if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
        raise HistoryError('INVALID_DIGEST')
    return value


def _number(value):
    if type(value) is not int or value < 0:
        raise HistoryError('INVALID_FILE_IDENTITY')
    return value


def _layout(value):
    if not isinstance(value, dict) or set(value) != {'directory_layout', 'filename_layout', 'separate_compilations'}:
        raise HistoryError('INVALID_LAYOUT')
    directories, parts = value['directory_layout'], value['filename_layout']
    if not isinstance(directories, list) or not directories or len(directories) > 20 or any(x not in ('artist', 'album', 'year', 'genre', 'compilation') for x in directories):
        raise HistoryError('INVALID_LAYOUT')
    if not isinstance(parts, list) or not parts or len(parts) > 50 or type(value['separate_compilations']) is not bool:
        raise HistoryError('INVALID_LAYOUT')
    for part in parts:
        if not isinstance(part, dict) or set(part) != {'type', 'value'}:
            raise HistoryError('INVALID_LAYOUT')
        if part['type'] == 'field' and part['value'] in ('track', 'title', 'artist', 'album', 'year'):
            continue
        if part['type'] == 'sep' and part['value'] in (' - ', ' ', '_', '.', '. '):
            continue
        raise HistoryError('INVALID_LAYOUT')
    if not any(x['type'] == 'field' and x['value'] == 'title' for x in parts):
        raise HistoryError('INVALID_LAYOUT')
    return {'directory_layout': list(directories), 'filename_layout': [dict(p) for p in parts], 'separate_compilations': value['separate_compilations']}


def _root_commitment_value(source_root, destination_root, nonce):
    roots=[]
    for value in (source_root, destination_root):
        path=Path(value)
        if not path.is_absolute() or not path.is_dir() or path.resolve(strict=True)!=path:
            raise HistoryError('INVALID_ROOT_BINDING')
        info=path.stat()
        roots.append({'path':str(path),'device':info.st_dev,'inode':info.st_ino})
    source,destination=map(lambda r:Path(r['path']),roots)
    if source==destination or source.is_relative_to(destination) or destination.is_relative_to(source):
        raise HistoryError('INVALID_ROOT_BINDING')
    data=json.dumps({'version':1,'nonce':nonce,'roots':roots},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')
    return hashlib.sha256(b'pedro.organization.root-binding.v1\0'+data).hexdigest()


def create_root_binding(source_root, destination_root):
    """Commit to private local roots without putting their paths in the DEX."""
    nonce=str(uuid.uuid4())
    return {'version':1,'nonce':nonce,'sha256':_root_commitment_value(source_root,destination_root,nonce)}


def verify_root_binding(binding, source_root, destination_root):
    if not isinstance(binding,dict) or set(binding)!={'version','nonce','sha256'} or type(binding['version']) is not int or binding['version']!=1 or _uuid(binding['nonce']).version!=4:
        raise HistoryError('INVALID_ROOT_BINDING')
    expected=_digest(binding['sha256'])
    if not hmac.compare_digest(expected,_root_commitment_value(source_root,destination_root,binding['nonce'])):
        raise HistoryError('ROOT_BINDING_MISMATCH')


def build_proposal(run_id, original_catalog_id, layout, mode, records, *, application_version, root_binding=None, scan_commitment=None, predecessor=None):
    """Build a portable Dennis generic plan without reading or moving files.

    Each record has exact keys: source, destination, sha256, size, device,
    inode, mtime_ns, metadata. Metadata accepts only documented music fields.
    The caller must obtain and validate those facts from a reviewed snapshot.
    """
    namespace = _uuid(run_id)
    if not isinstance(application_version, str) or not re.fullmatch(r'[0-9][0-9A-Za-z.+_-]{0,63}', application_version):
        raise HistoryError('INVALID_APPLICATION_VERSION')
    if original_catalog_id is not None:
        _uuid(original_catalog_id)
    if mode not in ('COPY', 'MOVE') or not isinstance(records, list) or not records:
        raise HistoryError('INVALID_ORGANIZATION_MODE')
    layout = _layout(layout)
    keys = {'source', 'destination', 'sha256', 'size', 'device', 'inode', 'mtime_ns', 'metadata'}
    metadata_keys = {'artist', 'album_artist', 'album', 'title', 'track', 'year', 'genre', 'is_compilation'}
    operations, sources, destinations = [], set(), set()
    for record in records:
        if not isinstance(record, dict) or set(record) not in (keys, keys | {'ctime_ns'}):
            raise HistoryError('INVALID_RECORD')
        src = 'source/' + _relative(record['source'])
        dst = 'destination/' + _relative(record['destination'])
        if src in sources or dst in destinations:
            raise HistoryError('DUPLICATE_PATH')
        sources.add(src); destinations.add(dst)
        digest = _digest(record['sha256']); size = _number(record['size'])
        device, inode, mtime = (_number(record[k]) for k in ('device', 'inode', 'mtime_ns'))
        metadata = record['metadata']
        if not isinstance(metadata, dict) or not set(metadata) <= metadata_keys:
            raise HistoryError('INVALID_METADATA')
        if any(not (v is None or type(v) in (str, int, bool)) or (isinstance(v, str) and len(v) > 4096) for v in metadata.values()):
            raise HistoryError('INVALID_METADATA')
        ident = str(uuid.uuid5(namespace, json.dumps([mode, src, dst], ensure_ascii=False, separators=(',', ':'))))
        before = {'path': src, 'presence': 'present', 'object_type': 'file', 'sha256': digest, 'size': size,
                  'physical_identity': {'device': device, 'inode': inode}}
        after_src = dict(before) if mode == 'COPY' else {'path': src, 'presence': 'absent'}
        operation_metadata = {'source_mtime_ns': mtime, 'recording': dict(metadata)}
        if 'ctime_ns' in record:
            operation_metadata['source_ctime_ns'] = _number(record['ctime_ns'])
        operations.append({'id': ident, 'type': mode, 'source': src, 'destination': dst,
            'preconditions': [before, {'path': dst, 'presence': 'absent'}],
            'postconditions': [after_src, {'path': dst, 'presence': 'present', 'object_type': 'file', 'sha256': digest, 'size': size}],
            'metadata': operation_metadata})
    operations.sort(key=lambda o: (o['source'], o['destination'], o['id']))
    metadata = {'application': 'pedro-organiza', 'application_version': application_version, 'history_version': 1, 'run_id': run_id,
                'original_catalog_id': original_catalog_id, 'layout': layout,
                'options': {'organization_mode': mode, 'collision_policy': 'reject', 'tag_policy': 'none'},
                'root_identifiers': ['source', 'destination']}
    if scan_commitment is not None:
        metadata['scan_commitment'] = _digest(scan_commitment)

    if predecessor is not None:
        required = {
            "run_id",
            "scan_uuid",
            "proposal_sha256",
            "before_dex_identity",
        }

        if not isinstance(predecessor, dict) or set(predecessor) != required:
            raise HistoryError("INVALID_PREDECESSOR")

        if original_catalog_id is None:
            raise HistoryError("PREDECESSOR_REQUIRES_CATALOG")

        if root_binding is None or scan_commitment is None:
            raise HistoryError("INCOMPLETE_RESTART_COMMITMENT")

        if _uuid(predecessor["run_id"]) == namespace:
            raise HistoryError("PREDECESSOR_ID_REUSED")

        _uuid(predecessor["scan_uuid"])
        _digest(predecessor["proposal_sha256"])
        _digest(predecessor["before_dex_identity"])

        metadata["predecessor"] = dict(predecessor)

    if root_binding is not None:
        if not isinstance(root_binding,dict) or set(root_binding)!={'version','nonce','sha256'} or type(root_binding['version']) is not int or root_binding['version']!=1 or _uuid(root_binding['nonce']).version!=4:
            raise HistoryError('INVALID_ROOT_BINDING')
        _digest(root_binding['sha256'])
        metadata['root_binding']=dict(root_binding)
    return {'schema': 'dennis.generic.plan.v1', 'operations': operations, 'metadata': metadata}


def _validate_proposal(proposal):
    """Accept only plans constructed from the documented portable contract."""
    try:
        meta = proposal['metadata']; operations = proposal['operations']
        if proposal['schema'] != 'dennis.generic.plan.v1' or not isinstance(operations, list):
            raise ValueError()
        mode = meta['options']['organization_mode']; records = []
        for op in operations:
            src, dst = op['source'], op['destination']
            if not src.startswith('source/') or not dst.startswith('destination/'):
                raise ValueError()
            before = op['preconditions'][0]
            physical = before['physical_identity']
            record = {'source': src[len('source/'):], 'destination': dst[len('destination/'):],
                'sha256': before['sha256'], 'size': before['size'], 'device': physical['device'],
                'inode': physical['inode'], 'mtime_ns': op['metadata']['source_mtime_ns'],
                'metadata': op['metadata']['recording']}
            if 'source_ctime_ns' in op['metadata']:
                record['ctime_ns'] = op['metadata']['source_ctime_ns']
            records.append(record)
        expected = build_proposal(meta['run_id'], meta['original_catalog_id'], meta['layout'], mode, records, application_version=meta['application_version'], root_binding=meta.get('root_binding'), scan_commitment=meta.get('scan_commitment'), predecessor=meta.get('predecessor'))
        if proposal != expected:
            raise ValueError()
    except (KeyError, IndexError, AttributeError, TypeError, ValueError):
        raise HistoryError('INVALID_PORTABLE_PROPOSAL') from None


def _private_dir(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise HistoryError('UNSAFE_HISTORY_DIRECTORY')
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise HistoryError('UNSAFE_HISTORY_DIRECTORY')
    return path


def _write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data); stream.flush(); os.fsync(stream.fileno())


def _read_file(path, limit=16 * 1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > limit:
            raise HistoryError('UNSAFE_HISTORY_FILE')
        result = stream.read(limit + 1)
        if len(result) > limit:
            raise HistoryError('HISTORY_FILE_TOO_LARGE')
        return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try: os.fsync(fd)
    finally: os.close(fd)


def prepare_proposal(history_root, proposal, dennis):
    """Persist a new unapproved proposal and return Dennis's plan identity."""
    root = _private_dir(history_root)
    _validate_proposal(proposal)
    run_id = proposal.get('metadata', {}).get('run_id')
    _uuid(run_id)
    run = root / run_id
    os.mkdir(run, 0o700)
    _sync_dir(root)
    data = _json(proposal)
    _write_new(run / 'proposal.json', data)
    result = dennis.validate(run / 'proposal.json')
    identity = result['plan_identity']
    if identity.get('profile') != 'legacy-json-v1':
        raise HistoryError('UNSUPPORTED_PLAN_IDENTITY')
    _digest(identity.get('sha256'))
    _write_new(run / 'proposal-identity.json', _json(identity))
    _sync_dir(run)
    return {'run_id': run_id, 'plan_identity': identity}


def publish_before(history_root, run_id, approved_identity, explicitly_approved, dennis):
    """Verify approval and publish a genuine, private Before DEX exclusively.

    Callers must supply the identity shown during review and an explicit user
    approval. This function is not a grant to execute physical operations.
    """
    if explicitly_approved is not True:
        raise HistoryError('EXPLICIT_APPROVAL_REQUIRED')
    root = _private_dir(history_root); _uuid(run_id)
    run = _private_dir(root / run_id)
    proposal_bytes = _read_file(run / 'proposal.json')
    proposal = json.loads(proposal_bytes)
    _validate_proposal(proposal)
    identity = json.loads(_read_file(run / 'proposal-identity.json'))
    job = run / ('.before-' + uuid.uuid4().hex)
    os.mkdir(job, 0o700); _sync_dir(run)
    _write_new(job / 'reviewed.json', proposal_bytes)
    current = dennis.validate(job / 'reviewed.json')['plan_identity']
    if not isinstance(approved_identity, dict) or identity != current or identity.get('profile') != 'legacy-json-v1' or approved_identity.get('profile') != identity['profile'] or not hmac.compare_digest(_digest(approved_identity.get('sha256')), _digest(identity.get('sha256'))):
        raise HistoryError('PROPOSAL_APPROVAL_MISMATCH')
    if proposal.get('metadata', {}).get('run_id') != run_id:
        raise HistoryError('RUN_ID_MISMATCH')
    envelope = {'schema': 'pedro.organization.before.v1', 'run_id': run_id, 'proposal': proposal,
                'proposal_identity': identity,
                'approval': {'kind': 'local_explicit', 'approved_proposal_identity': identity}}
    data = _json(envelope)
    _write_new(job / 'envelope.json', data)
    packed = dennis.pack(job / 'envelope.json', job / 'artifact.dex')
    extracted = dennis.extract(job / 'artifact.dex', job / 'verified.json')
    if packed.get('identity') != extracted.get('identity') or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), extracted.get('raw_sha256', '')) or _read_file(job / 'verified.json') != data:
        raise HistoryError('BEFORE_DEX_VERIFICATION_FAILED')
    fd = os.open(job / 'artifact.dex', os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fchmod(fd, 0o400)
        os.fsync(fd)
    finally: os.close(fd)
    _sync_dir(job)
    source_fd = os.open(job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        destination_fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            rename_noreplace(source_fd, 'artifact.dex', destination_fd, 'before.dex')
            os.fsync(source_fd)
            os.fsync(destination_fd)
        finally: os.close(destination_fd)
    finally: os.close(source_fd)
    return {'run_id': run_id, 'proposal_identity': identity, 'before_dex_identity': packed['identity'],
            'signature_status': extracted.get('signature_status'), 'trust_status': extracted.get('trust_status'),
            'path': str(run / 'before.dex')}

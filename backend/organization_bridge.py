"""Compare an approved semantic proposal with a post-ingestion executor plan.

This helper does not authorize or execute anything. Callers must independently
verify the approved proposal hash and obtain catalog identity from trusted
publication evidence, then use the existing executor's approval mechanism.
"""
from pathlib import Path


class OrganizationMismatch(ValueError):
    pass


_PRECONDITIONS = ('device', 'inode', 'size', 'mtime_ns', 'sha256')


def _projection(item):
    if not isinstance(item, dict) or item.get('action') not in ('copy', 'move'):
        raise OrganizationMismatch('UNSUPPORTED_OPERATION')
    try:
        source, destination = item['src_path'], item['dst_path']
        if not all(isinstance(v, str) and Path(v).is_absolute() and '..' not in Path(v).parts for v in (source, destination)):
            raise OrganizationMismatch('INVALID_PATH')
        precondition = item['source_precondition']
        fields = tuple(precondition[k] for k in _PRECONDITIONS)
        if any(type(v) is not int or v < 0 for v in fields[:4]):
            raise OrganizationMismatch('INVALID_SOURCE_PRECONDITION')
        digest = fields[4]
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise OrganizationMismatch('INVALID_SOURCE_PRECONDITION')
        return (item['action'], source, destination, *fields)
    except (KeyError, TypeError):
        raise OrganizationMismatch('INVALID_OPERATION') from None


def verify_projection(proposal, executor_result, trusted_database_id):
    """Require an exact one-to-one physical-operation and source match.

    No hash is returned and this function must never be used as authorization.
    """
    try:
        expected_path = proposal['database']
        plan = executor_result['plan']
        actual_path = plan['database']
        operations = proposal['actions']
        actual = plan['actions']
        if not isinstance(trusted_database_id, str) or not trusted_database_id or plan['database_id'] != trusted_database_id:
            raise OrganizationMismatch('DATABASE_IDENTITY_MISMATCH')
        if not isinstance(expected_path, str) or not Path(expected_path).is_absolute() or '..' in Path(expected_path).parts or expected_path != actual_path:
            raise OrganizationMismatch('DATABASE_PATH_MISMATCH')
        if not isinstance(operations, list) or not isinstance(actual, list):
            raise OrganizationMismatch('INVALID_OPERATIONS')
        projected = [_projection(item) for item in operations]
        observed = [_projection(item) for item in actual]
        if len(set(projected)) != len(projected) or len(set(observed)) != len(observed):
            raise OrganizationMismatch('DUPLICATE_OPERATION')
        if len({item[1] for item in projected}) != len(projected) or len({item[2] for item in projected}) != len(projected):
            raise OrganizationMismatch('DUPLICATE_PATH')
        ids = [(item.get('id'), item.get('file_id')) for item in actual]
        if any(type(a) is not int or a <= 0 or type(f) is not int or f <= 0 for a, f in ids):
            raise OrganizationMismatch('INVALID_CATALOG_IDENTIFIERS')
        if len({a for a, _ in ids}) != len(ids) or len({f for _, f in ids}) != len(ids):
            raise OrganizationMismatch('DUPLICATE_CATALOG_IDENTIFIERS')
        if sorted(projected) != sorted(observed):
            raise OrganizationMismatch('APPROVED_PROPOSAL_MISMATCH')
    except (KeyError, TypeError):
        raise OrganizationMismatch('INVALID_PLAN') from None

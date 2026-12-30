"""Installation-local organization verification evidence."""

import hashlib
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from backend.db_schema import validate_database_id
from backend.fs_atomic import rename_noreplace
from backend.organization_history import (
    _private_dir,
    _write_new,
    _read_file,
    _json,
    _sync_dir,
)


PROFILE = "pedro.organization.local.v1"


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-f]{64}", value
    ):
        raise ValueError("INVALID_LOCAL_DIGEST")
    return value


def _root(config, create=False):
    parent = _private_dir(Path(config))
    root = parent / "organization-local"

    if create:
        root.mkdir(mode=0o700, exist_ok=True)
        _sync_dir(parent)

    return _private_dir(root)


def _filename(run_id):
    return validate_database_id(run_id) + ".json"


def store_verified(
    config, *, run_id, database_id, scan_uuid,
    database, proposal_sha256, executor_plan_hash,
    operation_count,
):
    if type(operation_count) is not int or operation_count < 0:
        raise ValueError("INVALID_OPERATION_COUNT")

    database = Path(database)

    if not database.is_absolute():
        raise ValueError("INVALID_DATABASE_PATH")

    record = {
        "profile": PROFILE,
        "run_id": validate_database_id(run_id),
        "database_id": validate_database_id(database_id),
        "scan_uuid": validate_database_id(scan_uuid),
        "database": str(database),
        "proposal_sha256": _digest(proposal_sha256),
        "executor_plan_hash": _digest(executor_plan_hash),
        "operation_count": operation_count,
        "state": "binding_verified",
        "execution_authorized": False,
    }

    root = _root(config, create=True)
    target = _filename(run_id)

    envelope = {
        "record": record,
        "sha256": hashlib.sha256(_json(record)).hexdigest(),
    }

    temporary = ".pending-" + str(uuid4())

    _write_new(root / temporary, _json(envelope))

    fd = os.open(
        root,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )

    try:
        rename_noreplace(fd, temporary, fd, target)
        os.fsync(fd)
    finally:
        os.close(fd)

    return record


def read_verified(config, run_id):
    root = _root(config)
    path = root / _filename(run_id)

    envelope = json.loads(_read_file(path, 65536))

    if not isinstance(envelope, dict):
        raise ValueError("INVALID_LOCAL_EVIDENCE")

    record = envelope.get("record")

    if not isinstance(record, dict):
        raise ValueError("INVALID_LOCAL_EVIDENCE")

    if (
        envelope.get("sha256")
        != hashlib.sha256(_json(record)).hexdigest()
        or record.get("profile") != PROFILE
        or record.get("run_id") != run_id
        or record.get("state") != "binding_verified"
        or record.get("execution_authorized") is not False
    ):
        raise ValueError("INVALID_LOCAL_EVIDENCE")

    return record

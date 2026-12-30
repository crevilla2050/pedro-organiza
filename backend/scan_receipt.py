"""Single pending workstation publication per local Pedro configuration."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat

from backend import db_state, lock_service
from backend.fs_atomic import rename_noreplace
from backend.db_schema import validate_schema, validate_database_id


def pending_path():
    return Path(lock_service.LOCK_DIR) / "pending-scan.json"


def require_clear():
    try:
        pending_path().lstat()
    except FileNotFoundError:
        return
    raise RuntimeError("SCAN_RECOVERY_REQUIRED")


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("Unsafe catalog path")
    return [info.st_dev, info.st_ino]


def selection():
    return db_state.selection_bytes()


def encode(obj):
    return json.dumps(obj, sort_keys=True).encode()


def prepare(conn, scan_uuid, source, destination, review_hash):
    database_id, previous_scan_uuid = conn.execute(
        "SELECT database_id, last_scan_uuid FROM pedro_environment"
    ).fetchone()
    prior = selection()
    record = dict(scan_uuid=scan_uuid, database_id=database_id,
                  previous_scan_uuid=previous_scan_uuid, review_hash=review_hash,
                  source=str(source), destination=str(destination), inode=identity(source),
                  prior=None if prior is None else sha256(prior).hexdigest())
    path = pending_path()
    sync_dir(source.parent)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(encode([record, sha256(encode(record)).hexdigest()]))
        out.flush()
        os.fsync(out.fileno())
    sync_dir(path.parent)


def _check_sidecars(catalog):
    for suffix in ("-journal", "-wal", "-shm"):
        if os.path.lexists(str(catalog) + suffix):
            raise RuntimeError("Unexpected SQLite sidecar")


def _publication_state(
    source, dest, expected_inode, *, inspecting=False
):
    if (
        not source.is_absolute()
        or not dest.is_absolute()
        or source.parent != dest.parent
    ):
        raise RuntimeError("Invalid publication paths")

    if source == dest:
        if identity(source) != expected_inode:
            raise RuntimeError("Catalog replaced")
        return source

    staged = os.path.lexists(source)
    published = os.path.lexists(dest)

    if staged and published:
        raise RuntimeError("Publication conflict")

    if not staged and not published:
        raise RuntimeError("Catalog evidence missing")

    catalog = source if staged else dest

    if identity(catalog) != expected_inode:
        raise RuntimeError("Catalog replaced")

    if catalog.lstat().st_nlink != 1:
        raise RuntimeError("Unexpected catalog alias")

    if inspecting and staged:
        # Interrupted SQLite transactions may retain a rollback journal.
        # Publication still requires all sidecars to be absent.
        for suffix in ("-wal", "-shm"):
            if os.path.lexists(str(source) + suffix):
                raise RuntimeError("Unexpected SQLite sidecar")
    else:
        _check_sidecars(source)

    _check_sidecars(dest)

    return catalog


def _finish(expected):
    path = pending_path()
    identity(path)
    raw = path.read_bytes()
    record, checksum = json.loads(raw)
    if checksum != sha256(encode(record)).hexdigest() or record["scan_uuid"] != validate_database_id(expected):
        raise RuntimeError("Pending scan mismatch")
    source, dest = Path(record["source"]), Path(record["destination"])
    catalog = _publication_state(
        source, dest, record["inode"], inspecting=True
    )

    with closing(sqlite3.connect(
        catalog.as_uri() + "?mode=ro", uri=True
    )) as conn:
        conn.execute("BEGIN")
        validate_schema(conn)
        row = conn.execute("SELECT database_id,last_scan_uuid FROM pedro_environment").fetchone()
        if row != (record["database_id"], expected):
            raise RuntimeError("Scan commit unconfirmed")
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or conn.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Catalog integrity failure")
    desired = encode({"db_path": str(dest)})
    current = selection()
    if current != desired and (None if current is None else sha256(current).hexdigest()) != record["prior"]:
        raise RuntimeError("Active selection changed")
    if source != dest:
        with closing(sqlite3.connect(
            catalog.as_uri() + "?mode=ro", uri=True
        )) as conn:
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise RuntimeError("Unsupported staging journal mode")

        if catalog == source:
            directory = os.open(
                source.parent,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )

            try:
                held = os.fstat(directory)
                actual = source.parent.stat()

                if (
                    held.st_dev != actual.st_dev
                    or held.st_ino != actual.st_ino
                ):
                    raise RuntimeError("Publication directory changed")

                if _publication_state(
                    source, dest, record["inode"]
                ) != source:
                    raise RuntimeError("Publication state changed")

                if selection() != current or path.read_bytes() != raw:
                    raise RuntimeError("Recovery state changed")

                rename_noreplace(
                    directory, source.name,
                    directory, dest.name,
                )

                os.fsync(directory)

            finally:
                os.close(directory)

        if _publication_state(
            source, dest, record["inode"]
        ) != dest:
            raise RuntimeError("Publication verification failed")

    sync_dir(dest.parent)
    db_state._replace_active_locked(dest, current)
    if selection() != desired or identity(dest) != record["inode"] or path.read_bytes() != raw:
        raise RuntimeError("Scan state changed")
    path.unlink()
    sync_dir(path.parent)
    return str(dest)


def finish(scan_uuid, *, workstation_locked=False):
    outer = None if workstation_locked else lock_service.acquire_lock("workstation-scan")
    try:
        inner = lock_service.acquire_lock("apply")
        try:
            return _finish(scan_uuid)
        finally:
            lock_service.release_lock(inner)
    finally:
        if outer is not None:
            lock_service.release_lock(outer)


def _ack_rollback(expected):
    """Preserve evidence and release an uncommitted scan for retry."""
    path = pending_path()
    identity(path)
    raw = path.read_bytes()
    record, checksum = json.loads(raw)

    if checksum != sha256(encode(record)).hexdigest():
        raise RuntimeError("Pending scan checksum mismatch")

    if record["scan_uuid"] != validate_database_id(expected):
        raise RuntimeError("Pending scan mismatch")

    if "previous_scan_uuid" not in record:
        raise RuntimeError("Previous scan identity unavailable")

    previous = record["previous_scan_uuid"]

    if previous is not None:
        validate_database_id(previous)

    if previous == expected:
        raise RuntimeError("Ambiguous scan identities")

    validate_database_id(record["database_id"])

    source = Path(record["source"])
    dest = Path(record["destination"])

    if (
        not source.is_absolute()
        or not dest.is_absolute()
        or source.parent != dest.parent
        or identity(source) != record["inode"]
    ):
        raise RuntimeError("Catalog replaced")

    if source != dest and os.path.lexists(dest):
        raise RuntimeError("Unexpected published catalog")

    current = selection()
    current_hash = None if current is None else sha256(current).hexdigest()

    if current_hash != record["prior"]:
        raise RuntimeError("Active selection changed")

    uri = source.as_uri() + "?mode=rw"

    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("BEGIN IMMEDIATE")

        try:
            validate_schema(conn)

            row = conn.execute(
                "SELECT database_id,last_scan_uuid "
                "FROM pedro_environment"
            ).fetchone()

            if row[0] != record["database_id"]:
                raise RuntimeError("Database identity mismatch")

            if row[1] == expected:
                raise RuntimeError("Scan already committed")

            if row[1] != previous:
                raise RuntimeError("Unexpected scan generation")

            if conn.execute(
                "PRAGMA integrity_check"
            ).fetchall() != [("ok",)]:
                raise RuntimeError("Catalog integrity failure")

            if conn.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Foreign key integrity failure")

            if (
                identity(source) != record["inode"]
                or selection() != current
                or path.read_bytes() != raw
                or (source != dest and os.path.lexists(dest))
            ):
                raise RuntimeError("Recovery state changed")

            archive = path.with_name(
                f"rolled-back-{expected}.json"
            )

            try:
                os.link(path, archive, follow_symlinks=False)
            except FileExistsError:
                if (
                    identity(archive) != identity(path)
                    or archive.read_bytes() != raw
                ):
                    raise RuntimeError("Recovery archive conflict")

            sync_dir(path.parent)

            if (
                identity(archive) != identity(path)
                or archive.read_bytes() != raw
            ):
                raise RuntimeError("Recovery evidence mismatch")

            path.unlink()
            sync_dir(path.parent)

        finally:
            conn.rollback()

    return {
        "status": "rollback_acknowledged",
        "scan_uuid": expected,
        "database_id": record["database_id"],
        "retry_permitted": True,
        "evidence": str(archive),
    }


def acknowledge_rollback(scan_uuid):
    outer = lock_service.acquire_lock("workstation-scan")

    try:
        inner = lock_service.acquire_lock("apply")

        try:
            return _ack_rollback(scan_uuid)
        finally:
            lock_service.release_lock(inner)
    finally:
        lock_service.release_lock(outer)

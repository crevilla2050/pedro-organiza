"""Authoritative active catalog selection."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import tempfile

from backend.paths import BASE_CONFIG_DIR
from backend import lock_service


CONFIG_DIR = Path(BASE_CONFIG_DIR)
ACTIVE_DB_FILE = CONFIG_DIR / "active_db.json"


def _sync_directory(directory):
    fd = os.open(
        directory,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def selection_bytes():
    try:
        info = ACTIVE_DB_FILE.lstat()
    except FileNotFoundError:
        return None

    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("UNSAFE_ACTIVE_SELECTION")

    fd = os.open(
        ACTIVE_DB_FILE,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
    )

    with os.fdopen(fd, "rb") as stream:
        held = os.fstat(stream.fileno())

        if (
            not stat.S_ISREG(held.st_mode)
            or (held.st_dev, held.st_ino)
            != (info.st_dev, info.st_ino)
        ):
            raise RuntimeError("ACTIVE_SELECTION_CHANGED")

        return stream.read()


@contextmanager
def selection_lock():
    outer = lock_service.acquire_lock("workstation-scan")

    try:
        inner = lock_service.acquire_lock("apply")

        try:
            from backend.scan_receipt import require_clear

            require_clear()
            yield
        finally:
            lock_service.release_lock(inner)
    finally:
        lock_service.release_lock(outer)


def _replace_active_locked(db_path, expected):
    """Caller must already hold workstation-scan and apply."""
    active = ACTIVE_DB_FILE

    active.parent.mkdir(
        mode=0o700,
        parents=True,
        exist_ok=True,
    )

    desired = json.dumps(
        {"db_path": str(db_path)},
        sort_keys=True,
    ).encode()

    if selection_bytes() != expected:
        raise RuntimeError("ACTIVE_SELECTION_CHANGED")

    if expected != desired:
        fd, name = tempfile.mkstemp(
            prefix=".active-scan-",
            dir=active.parent,
        )

        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(desired)
                stream.flush()
                os.fsync(stream.fileno())

            if selection_bytes() != expected:
                raise RuntimeError("ACTIVE_SELECTION_CHANGED")

            os.replace(name, active)

        except BaseException:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
            raise

    _sync_directory(active.parent)

    if selection_bytes() != desired:
        raise RuntimeError("ACTIVE_SELECTION_VERIFY_FAILED")


def _activate_locked(db_path, *, allow_create=False):
    """Validate or initialize while holding both coordination locks."""
    from backend.playlists.resolver import open_catalog_readonly

    if not db_path:
        raise ValueError("NO_PATH_PROVIDED")

    expected = selection_bytes()
    candidate = Path(db_path).expanduser()

    if candidate.is_symlink():
        raise RuntimeError("UNSAFE_DATABASE_PATH")

    resolved = candidate.resolve(strict=False)

    if allow_create and not resolved.exists():
        from backend.consolidate_music import create_db

        conn = create_db(str(resolved))
        conn.close()

    before = resolved.lstat()

    if not stat.S_ISREG(before.st_mode):
        raise RuntimeError("INVALID_DATABASE_PATH")

    conn = open_catalog_readonly(str(resolved))

    try:
        after = resolved.lstat()

        if (
            not stat.S_ISREG(after.st_mode)
            or (before.st_dev, before.st_ino)
            != (after.st_dev, after.st_ino)
        ):
            raise RuntimeError("DATABASE_IDENTITY_CHANGED")

        _replace_active_locked(resolved, expected)
    finally:
        conn.close()

    return str(resolved)


def set_active_db(db_path: str):
    with selection_lock():
        _activate_locked(db_path)


def initialize_and_activate(db_path: str):
    with selection_lock():
        return _activate_locked(db_path, allow_create=True)


def get_active_db() -> str | None:
    raw = selection_bytes()

    if raw is None:
        return None

    document = json.loads(raw)

    if not isinstance(document, dict):
        raise RuntimeError("INVALID_ACTIVE_SELECTION")

    value = document.get("db_path")

    if not isinstance(value, str) or not Path(value).is_absolute():
        raise RuntimeError("INVALID_ACTIVE_SELECTION")

    return value


def clear_active_db():
    with selection_lock():
        current = selection_bytes()

        if current is None:
            return

        if selection_bytes() != current:
            raise RuntimeError("ACTIVE_SELECTION_CHANGED")

        ACTIVE_DB_FILE.unlink()
        _sync_directory(ACTIVE_DB_FILE.parent)

        if selection_bytes() is not None:
            raise RuntimeError("ACTIVE_SELECTION_VERIFY_FAILED")

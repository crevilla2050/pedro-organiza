from pathlib import Path
import json
import os
import uuid
from datetime import datetime, timezone

from backend.paths import BASE_CONFIG_DIR


LOCK_DIR = Path(BASE_CONFIG_DIR) / "locks"
LOCK_DIR.mkdir(parents=True, exist_ok=True)
_OWNED_LOCKS = {}


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


class LockError(RuntimeError):
    pass


def acquire_lock(name: str):
    """
    Acquire a named lock.

    Raises LockError if the lock already exists.
    """

    lock_path = LOCK_DIR / f"{name}.lock"

    payload = {
        "created_at": _utc_now(),
        "pid": os.getpid(),
        "token": uuid.uuid4().hex,
        "operation": name,
    }

    try:
        with lock_path.open("x", encoding="utf-8") as lock_file:
            json.dump(payload, lock_file, indent=2)
    except FileExistsError:
        try:
            data = json.loads(lock_path.read_text())
            created = data.get("created_at", "unknown")
            pid = data.get("pid", "unknown")
        except Exception:
            created = "unknown"
            pid = "unknown"

        raise LockError(
            f"{name} already running.\n"
            f"Lock created_at={created}, pid={pid}\n"
            f"If you are sure this is stale, remove:\n{lock_path}"
        )

    _OWNED_LOCKS[lock_path] = payload["token"]

    return lock_path


def release_lock(lock_path: Path):
    """
    Always call from a finally block.
    """

    try:
        token = _OWNED_LOCKS.pop(lock_path, None)
        if token and json.loads(lock_path.read_text()).get("token") == token:
            lock_path.unlink()
    except Exception:
        # Never crash while releasing a lock.
        pass

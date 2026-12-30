"""Process-owned POSIX coordination; legacy marker files fail closed.

Mixed-version operation is prohibited: stop older Pedro processes before upgrade.
The persistent descriptor-lock files are never unlinked by this module.
"""
from pathlib import Path
import json
import os
import re
import stat
import threading
from datetime import datetime, timezone

from backend.paths import BASE_CONFIG_DIR

LOCK_DIR = Path(BASE_CONFIG_DIR) / 'locks'
_OWNED_LOCKS = {}
_GUARD = threading.RLock()


class LockError(RuntimeError):
    pass


class LockHandle(type(Path())):
    """Identity-bound handle returned only to the lock owner."""
    pass


def _after_fork():
    global _GUARD
    _GUARD = threading.RLock()
    for lease in _OWNED_LOCKS.values():
        for key in ('fd', 'dfd'):
            try: os.close(lease[key])
            except OSError: pass
    _OWNED_LOCKS.clear()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_after_fork)


def _directory():
    if os.name != 'posix' or not all(hasattr(os, n) for n in ('O_DIRECTORY', 'O_NOFOLLOW')) or os.open not in os.supports_dir_fd:
        raise LockError('Reliable coordination is unavailable on this platform')
    root = Path(LOCK_DIR)
    try:
        if not root.is_absolute(): raise ValueError()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for parent in (root, *root.parents):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode): raise ValueError()
            if info.st_mode & 0o022 and not (info.st_mode & stat.S_ISVTX and info.st_uid in (0, os.geteuid())):
                raise ValueError()
        info = root.lstat()
        if root.resolve(strict=True) != root or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError()
        dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        actual = os.fstat(dfd)
        if (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino):
            os.close(dfd); raise ValueError()
        return root, dfd
    except (OSError, ValueError):
        raise LockError('Unsafe or unavailable lock directory') from None


def _verify(dfd, filename, fd):
    held = os.fstat(fd)
    entry = os.stat(filename, dir_fd=dfd, follow_symlinks=False)
    if (not stat.S_ISREG(held.st_mode) or held.st_uid != os.geteuid()
            or stat.S_IMODE(held.st_mode) != 0o600 or held.st_nlink != 1
            or (held.st_dev, held.st_ino) != (entry.st_dev, entry.st_ino)):
        raise LockError('Unsafe or replaced coordination file')


def _legacy_name(name):
    return 'scan.lock' if name == 'workstation-scan' else name + '.lock'


def _legacy_absent(dfd, name):
    try: os.stat(_legacy_name(name), dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError: return
    raise LockError('Legacy marker requires review')


def acquire_lock(name: str):
    if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', name):
        raise LockError('Invalid operation lock name')
    try: import fcntl
    except ImportError: raise LockError('Reliable coordination is unavailable') from None
    with _GUARD:
        root, dfd = _directory()
        path = root / (name + '.coord')
        if path in _OWNED_LOCKS:
            os.close(dfd); raise LockError('Operation lock already held')
        if name == 'workstation-scan' and any(x['thread'] == threading.get_ident() and x['name'] == 'apply' for x in _OWNED_LOCKS.values()):
            os.close(dfd); raise LockError('Invalid lock acquisition order')
        fd = None
        try:
            _legacy_absent(dfd, name)
            fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
            _verify(dfd, path.name, fd)
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: raise LockError('Operation already running') from None
            _verify(dfd, path.name, fd)
            _legacy_absent(dfd, name)
            entry = root.lstat(); held = os.fstat(dfd)
            if (entry.st_dev, entry.st_ino) != (held.st_dev, held.st_ino): raise LockError('Lock directory replaced')
            # Diagnostic data is informational only, never proof of ownership.
            data = json.dumps({'pid': os.getpid(), 'operation': name,
                               'created_at': datetime.now(timezone.utc).isoformat()}).encode()
            os.lseek(fd, 0, os.SEEK_SET); os.ftruncate(fd, 0)
            with os.fdopen(os.dup(fd), 'wb') as stream:
                stream.write(data); stream.flush(); os.fsync(stream.fileno())
            handle = LockHandle(path)
            _OWNED_LOCKS[path] = {'fd': fd, 'dfd': dfd, 'handle': handle, 'pid': os.getpid(), 'thread': threading.get_ident(), 'name': name}
            return handle
        except (OSError, ValueError, LockError) as exc:
            if fd is not None: os.close(fd)
            os.close(dfd)
            if isinstance(exc, LockError): raise
            raise LockError('Coordination unavailable') from None


def release_lock(lock_path):
    import fcntl
    with _GUARD:
        path = Path(lock_path)
        lease = _OWNED_LOCKS.get(path)
        if not lease or lease['handle'] is not lock_path or lease['pid'] != os.getpid() or lease['thread'] != threading.get_ident():
            return
        _OWNED_LOCKS.pop(path)
        try: fcntl.flock(lease['fd'], fcntl.LOCK_UN)
        finally:
            os.close(lease['fd']); os.close(lease['dfd'])


def require_owned(name: str):
    """Require this thread's still-valid lease; never acquire or release it."""
    with _GUARD:
        for path, lease in _OWNED_LOCKS.items():
            if lease['name'] == name and lease['pid'] == os.getpid() and lease['thread'] == threading.get_ident():
                _verify(lease['dfd'], path.name, lease['fd'])
                return
    raise LockError('Required operation lock is not owned')

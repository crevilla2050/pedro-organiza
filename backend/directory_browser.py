"""Read-only, root-confined directory browsing for the local workstation."""
import os
import re
import stat
from pathlib import Path

ROOT_ENV = {'source': 'PEDRO_SOURCE_ROOT', 'target': 'PEDRO_TARGET_ROOT', 'database': 'PEDRO_DATABASE_ROOT'}
_SIDECARS = ('', '-wal', '-shm', '-journal')


def _name(raw):
    if not isinstance(raw, str) or not raw or raw != raw.strip() or raw in ('.', '..'):
        raise ValueError('INVALID_FILENAME')
    if any(ord(c) < 32 or c in '/\\:*?"<>|' for c in raw) or raw.endswith('.'):
        raise ValueError('INVALID_FILENAME')
    result = raw if raw.lower().endswith('.sqlite') else raw + '.sqlite'
    if len(result.encode('utf-8')) > 240 or result.lower() == '.sqlite':
        raise ValueError('INVALID_FILENAME')
    return result


def _available(dfd, name):
    for suffix in _SIDECARS:
        try:
            os.stat(name + suffix, dir_fd=dfd, follow_symlinks=False)
            return False
        except FileNotFoundError:
            continue
    return True


def browse(purpose, requested=None, filename=None):
    if purpose not in ROOT_ENV:
        raise ValueError('INVALID_PURPOSE')
    configured = os.environ.get(ROOT_ENV[purpose])
    if not configured:
        raise RuntimeError('BROWSE_ROOT_UNAVAILABLE')
    root = Path(configured)
    if not root.is_absolute() or '..' in root.parts or root.resolve(strict=True) != root:
        raise ValueError('INVALID_ROOT')
    path = root if requested in (None, '') else Path(requested)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('UNSAFE_PATH')
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ValueError('OUTSIDE_AUTHORIZED_ROOT') from None
    if not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_DIRECTORY') or os.open not in os.supports_dir_fd:
        raise RuntimeError('BROWSE_UNAVAILABLE')
    fd = None
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        for part in relative.parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd);fd = child
        entries = []
        with os.scandir(fd) as directory:
            for entry in directory:
                if entry.is_dir(follow_symlinks=False):
                    entries.append(entry.name)
        entries.sort(key=lambda value: (value.casefold(), value))
        stats = os.fstatvfs(fd)
        result = {'current': str(path), 'root': str(root), 'parent': str(path.parent) if path != root else None,
                  'directories': entries, 'available_bytes': stats.f_bavail * stats.f_frsize}
        if purpose == 'database':
            index = 0
            while True:
                suggestion = 'Pedro-Organiza.sqlite' if index == 0 else f'Pedro-Organiza-{index:03d}.sqlite'
                if _available(fd, suggestion): break
                index += 1
                if index > 999999: raise RuntimeError('NO_FILENAME_AVAILABLE')
            result['suggested_filename'] = suggestion
            if filename is not None:
                normalized = _name(filename)
                result['filename'] = normalized
                result['filename_available'] = _available(fd, normalized)
        elif filename is not None:
            raise ValueError('INVALID_FILENAME_PURPOSE')
        return result
    finally:
        if fd is not None: os.close(fd)

"""Volatile capacity checks; measurements do not reserve filesystem space."""
import os
from pathlib import Path


class CapacityError(RuntimeError):
    def __init__(self, diagnostic):
        self.diagnostic = diagnostic
        super().__init__(diagnostic['code'])


def _destination_fd(destination, roots):
    # Reuse Pedro's descriptor-relative, no-follow authorized-root traversal.
    from backend.execute_actions import open_authorized_parent
    path = Path(destination)
    if not path.is_absolute() or '..' in path.parts or not path.name:
        raise RuntimeError('INVALID_DESTINATION')
    ancestor = path.parent
    while True:
        try:
            fd, _ = open_authorized_parent(ancestor / '.pedro-capacity-probe', roots)
            return fd
        except (FileNotFoundError, NotADirectoryError):
            parent = ancestor.parent
            if parent == ancestor:
                raise RuntimeError('DESTINATION_CAPACITY_UNAVAILABLE')
            ancestor = parent


def _available(fd):
    info = os.fstatvfs(fd)
    if info.f_frsize <= 0 or info.f_bavail < 0:
        raise OSError('invalid filesystem capacity')
    return info.f_bavail * info.f_frsize


def capacity_report(items, roots, *, enforce=False):
    """Aggregate allocation requirements by verified destination device."""
    budgets = {}
    for item in items:
        if item.get('delete_mode') == 'permanent' or not item.get('dst_path'):
            continue
        destination = str(item['dst_path'])
        try:
            fd = _destination_fd(destination, roots)
            try:
                device = os.fstat(fd).st_dev
                required = int(item['source_precondition']['size'])
                source_device = int(item['source_precondition']['device'])
                if required < 0:
                    raise ValueError('negative size')
                if item['action'] != 'copy' and source_device == device:
                    continue
                available = _available(fd)
            finally:
                os.close(fd)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            raise CapacityError({'code': 'DESTINATION_CAPACITY_UNAVAILABLE',
                                 'destination': destination}) from exc
        if device not in budgets:
            budgets[device] = {'device': device, 'destination': destination,
                               'required_bytes': 0, 'available_bytes': available}
        entry = budgets[device]
        entry['required_bytes'] += required
        entry['available_bytes'] = min(entry['available_bytes'], available)
    result = []
    for entry in budgets.values():
        entry['missing_bytes'] = max(0, entry['required_bytes'] - entry['available_bytes'])
        if entry['missing_bytes']:
            entry['code'] = 'INSUFFICIENT_DISK_SPACE'
            if enforce:
                raise CapacityError(dict(entry))
        result.append(entry)
    return result

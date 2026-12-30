"""Reserve Pedro's reversible-deletion backups from ordinary library work."""
import os
from pathlib import Path


def is_reserved(path):
    candidate = Path(path)
    return '.deleted_files' in candidate.parts or '.deleted_files' in candidate.resolve().parts


def walk_library(root, *, strict=False):
    """Yield descendants while pruning reserved deletion backups."""
    if is_reserved(root):
        return
    def onerror(error):
        if strict:
            raise error

    for current, directories, files in os.walk(root, followlinks=False, onerror=onerror):
        base = Path(current)
        directories[:] = [name for name in directories if not is_reserved(base / name)
                          and (not strict or not (base / name).is_symlink())]
        for name in (files if strict else directories + files):
            path = base / name
            if not is_reserved(path):
                yield path

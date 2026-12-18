"""Reserve Pedro's reversible-deletion backups from ordinary library work."""
import os
from pathlib import Path


def is_reserved(path):
    candidate = Path(path)
    return '.deleted_files' in candidate.parts or '.deleted_files' in candidate.resolve().parts


def walk_library(root):
    """Yield descendants while pruning reserved deletion backups."""
    if is_reserved(root):
        return
    for current, directories, files in os.walk(root, followlinks=False):
        base = Path(current)
        directories[:] = [name for name in directories if not is_reserved(base / name)]
        for name in directories + files:
            path = base / name
            if not is_reserved(path):
                yield path

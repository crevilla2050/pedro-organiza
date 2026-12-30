"""Shared atomic filesystem operations."""

import ctypes
import os
import sys


def rename_noreplace(src_fd, src_name, dst_fd, dst_name):
    if sys.platform != "linux":
        raise RuntimeError("UNSUPPORTED_PLATFORM")
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise RuntimeError("RENAME_NOREPLACE_UNAVAILABLE")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src_fd, os.fsencode(src_name), dst_fd, os.fsencode(dst_name), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))

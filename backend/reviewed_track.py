"""Linux workstation audio snapshots with bounded memory use."""

from contextlib import contextmanager
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import stat


MAX_TRACK_BYTES = 256 * 1024 * 1024
MIN_FREE_BYTES = 512 * 1024 * 1024
BLOCK_SIZE = 1024 * 1024
DISK_STAGING_DIR = Path("/tmp")


def _check_source(info, row):
    actual = (
        info.st_dev, info.st_ino, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )
    expected = (
        row["device"], row["inode"], row["size"],
        row["mtime_ns"], row["ctime_ns"],
    )

    if not stat.S_ISREG(info.st_mode) or actual != expected:
        raise ValueError("SOURCE_CHANGED_DURING_SCAN")


def _copy(source, fd, size):
    remaining = size

    while remaining:
        block = source.read(min(remaining, BLOCK_SIZE))

        if not block:
            raise ValueError("SOURCE_CHANGED_DURING_SCAN")

        view = memoryview(block)

        while view:
            written = os.write(fd, view)

            if written <= 0:
                raise OSError("Incomplete audio snapshot")

            view = view[written:]

        remaining -= len(block)

    os.lseek(fd, 0, os.SEEK_SET)


def _verify_disk_snapshot(fd, row):
    info = os.fstat(fd)

    if info.st_size != row["size"] or info.st_nlink != 0:
        raise ValueError("INVALID_DISK_SNAPSHOT")

    digest = hashlib.sha256()
    offset = 0

    while offset < row["size"]:
        block = os.pread(
            fd,
            min(BLOCK_SIZE, row["size"] - offset),
            offset,
        )

        if not block:
            raise ValueError("INCOMPLETE_DISK_SNAPSHOT")

        digest.update(block)
        offset += len(block)

    if digest.hexdigest() != row["sha256"]:
        raise ValueError("DISK_SNAPSHOT_INTEGRITY_FAILURE")


@contextmanager
def _memory_snapshot(source, row):
    fd = os.memfd_create(
        "pedro-track",
        os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING,
    )

    try:
        _copy(source, fd, row["size"])

        seals = (
            fcntl.F_SEAL_WRITE
            | fcntl.F_SEAL_GROW
            | fcntl.F_SEAL_SHRINK
            | fcntl.F_SEAL_SEAL
        )

        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, seals)

        yield fd
    finally:
        os.close(fd)


@contextmanager
def _disk_snapshot(source, row):
    directory = os.open(
        DISK_STAGING_DIR,
        os.O_RDONLY | os.O_DIRECTORY
        | os.O_NOFOLLOW | os.O_CLOEXEC,
    )

    reader = None

    try:
        space = os.fstatvfs(directory)
        available = space.f_bavail * space.f_frsize

        if available < row["size"] + MIN_FREE_BYTES:
            raise OSError(
                errno.ENOSPC,
                "INSUFFICIENT_STAGING_SPACE",
            )

        writer = os.open(
            ".",
            os.O_TMPFILE | os.O_EXCL
            | os.O_RDWR | os.O_CLOEXEC,
            0o600,
            dir_fd=directory,
        )

        try:
            os.posix_fallocate(writer, 0, row["size"])
            _copy(source, writer, row["size"])

            os.fchmod(writer, 0o400)

            reader = os.open(
                f"/proc/self/fd/{writer}",
                os.O_RDONLY | os.O_CLOEXEC,
            )

            before = os.fstat(writer)
            after = os.fstat(reader)

            if (
                before.st_dev != after.st_dev
                or before.st_ino != after.st_ino
                or after.st_nlink != 0
            ):
                raise ValueError("DISK_SNAPSHOT_IDENTITY_FAILURE")

        finally:
            os.close(writer)

        _verify_disk_snapshot(reader, row)

        yield reader

        _verify_disk_snapshot(reader, row)

    finally:
        if reader is not None:
            os.close(reader)

        os.close(directory)


@contextmanager
def reviewed_track(path, row):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

    with os.fdopen(os.open(path, flags), "rb") as source:
        _check_source(os.fstat(source.fileno()), row)

        factory = (
            _memory_snapshot
            if row["size"] <= MAX_TRACK_BYTES
            else _disk_snapshot
        )

        with factory(source, row) as fd:
            _check_source(os.fstat(source.fileno()), row)

            yield Path("/proc/self/fd") / str(fd), fd

            _check_source(os.fstat(source.fileno()), row)
            _check_source(path.lstat(), row)

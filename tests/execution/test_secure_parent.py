import os

import pytest

from backend.execute_actions import open_authorized_parent


def test_open_parent_rejects_symlink_ancestor(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        open_authorized_parent(root / "link" / "destination.wav", [root])
    assert list(outside.iterdir()) == []


def test_open_parent_yields_directory_and_basename(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    child = root / "album"
    child.mkdir()
    fd, name = open_authorized_parent(child / "destination.wav", [root])
    try:
        assert name == "destination.wav"
        assert os.fstat(fd).st_ino == child.stat().st_ino
    finally:
        os.close(fd)


def test_open_parent_rejects_traversal(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    with pytest.raises(RuntimeError, match="INVALID_DESTINATION"):
        open_authorized_parent(root / ".." / "outside.wav", [root])

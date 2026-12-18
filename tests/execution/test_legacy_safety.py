import ast
import os
from pathlib import Path
import subprocess
import sys

import pytest


def test_old_executor_rejects_pending_actions(tmp_path):
    from backend.execute_actions import execute_actions
    source = tmp_path / "song.wav"
    source.write_bytes(b"test audio")
    with pytest.raises(RuntimeError, match="APPROVED_EXECUTION_NOT_AVAILABLE"):
        execute_actions(tmp_path / "missing.sqlite", trash_root=tmp_path / "trash")
    assert source.read_bytes() == b"test audio"
    assert not (tmp_path / "trash").exists()


def test_web_direct_delete_function_is_disabled():
    tree = ast.parse(Path("api.py").read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "apply_deletions")
    assert len(fn.body) == 1
    assert isinstance(fn.body[0], ast.Raise)


def test_cleanup_executor_is_disabled_without_touching_files(tmp_path):
    from backend.cleanup_after_apply import execute_cleanup, scan_deletable_dirs
    directory = tmp_path / "empty"
    directory.mkdir()
    assert directory in scan_deletable_dirs(tmp_path)[0]
    with pytest.raises(RuntimeError, match="DIRECTORY_CLEANUP_DISABLED"):
        execute_cleanup(tmp_path / "missing.sqlite")
    assert directory.exists() and not (tmp_path / "missing.sqlite").exists()


def test_artwork_writes_are_disabled_before_access(tmp_path):
    from backend.resize_images import normalize_image
    from tools.enrichment.embed_album_art import embed_mp3, embed_flac, embed_m4a
    target = tmp_path / "cover.jpg"
    target.write_bytes(b"original")
    with pytest.raises(RuntimeError, match="ARTWORK_WRITING_DISABLED"):
        normalize_image(target)
    for embed in (embed_mp3, embed_flac, embed_m4a):
        with pytest.raises(RuntimeError, match="ARTWORK_WRITING_DISABLED"):
            embed(target, b"image")
    assert target.read_bytes() == b"original"


def test_target_inspection_does_not_overwrite_existing_probe(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    probe = target / ".pedro_write_test.tmp"
    probe.write_bytes(b"user data")
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    code = "from backend.startup_service import inspect_target_dir; import sys; assert inspect_target_dir(sys.argv[1],sys.argv[2])['is_writable']"
    result = subprocess.run([sys.executable, "-c", code, str(source), str(target)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert probe.read_bytes() == b"user data"

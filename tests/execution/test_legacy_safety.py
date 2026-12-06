import ast
from pathlib import Path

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

import importlib
import sys

import pytest


@pytest.fixture
def locks(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in ("backend.lock_service", "backend.paths"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("backend.lock_service")
    monkeypatch.setattr(module, "LOCK_DIR", tmp_path)
    return module


def test_lock_is_exclusive_and_released_by_owner(locks):
    path = locks.acquire_lock("apply")
    with pytest.raises(locks.LockError):
        locks.acquire_lock("apply")
    locks.release_lock(path)
    assert not path.exists()


def test_release_does_not_remove_another_owner_lock(locks):
    path = locks.acquire_lock("apply")
    path.write_text('{"token": "replacement"}')
    locks.release_lock(path)
    assert path.exists()

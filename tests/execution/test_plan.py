import sqlite3

import pytest

from backend.preview_service import build_execution_plan
from backend.db_schema import initialize_schema


def make_db(tmp_path):
    db = tmp_path / "test.sqlite"
    source = tmp_path / "track.wav"
    source.write_bytes(b"disposable audio")
    with sqlite3.connect(db) as conn:
        initialize_schema(conn)
        conn.execute(
            "INSERT INTO files (id, original_path, lifecycle_state) "
            "VALUES (1, ?, 'new')",
            (str(source),),
        )
        conn.execute(
            "INSERT INTO actions "
            "(id, file_id, action, src_path, dst_path, status, created_at) "
            "VALUES (1, 1, 'move', ?, ?, 'pending', CURRENT_TIMESTAMP)",
            (str(source), str(tmp_path / "out.wav")),
        )
    return db, source


def test_plan_is_stable_and_read_only(tmp_path):
    db, source = make_db(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    one = build_execution_plan(db, [tmp_path])
    two = build_execution_plan(db, [tmp_path])
    assert one == two
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    source.write_bytes(b"changed")
    assert build_execution_plan(db, [tmp_path])["plan_hash"] != one["plan_hash"]


def test_plan_rejects_outside_source(tmp_path):
    db, _ = make_db(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(RuntimeError, match="SOURCE_OUTSIDE_AUTHORIZED_ROOTS"):
        build_execution_plan(db, [other])


def test_plan_rejects_incompatible_database(tmp_path):
    db = tmp_path / "empty.sqlite"
    sqlite3.connect(db).close()
    with pytest.raises(RuntimeError, match="INCOMPATIBLE_ACTION_SCHEMA"):
        build_execution_plan(db, [tmp_path])


@pytest.mark.parametrize("kind", ["outside", "traversal", "symlink", "exists"])
def test_plan_rejects_unsafe_destinations(tmp_path, kind):
    db, source = make_db(tmp_path)
    if kind == "outside":
        destination = tmp_path.parent / "outside.wav"
    elif kind == "traversal":
        destination = tmp_path / "sub" / ".." / "out.wav"
    elif kind == "symlink":
        (tmp_path / "link").symlink_to(tmp_path.parent, target_is_directory=True)
        destination = tmp_path / "link" / "out.wav"
    else:
        destination = source
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE actions SET dst_path=?", (str(destination),))
    with pytest.raises(RuntimeError, match="DESTINATION"):
        build_execution_plan(db, [tmp_path])
    assert source.read_bytes() == b"disposable audio"

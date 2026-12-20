import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from backend.db_schema import initialize_schema, schema_signature
from backend.playlists import mixtape
from backend.playlists.contract import validate_playlist
from backend.playlists.resolver import get_database_identity, resolve_track


@pytest.fixture
def case(tmp_path):
    db = tmp_path / "test.sqlite"
    audio = [tmp_path / "one.wav", tmp_path / "two.wav"]
    for i, path in enumerate(audio):
        path.write_bytes(f"disposable audio {i}".encode())
    with sqlite3.connect(db) as conn:
        initialize_schema(conn)
        for i, path in enumerate(audio, 1):
            conn.execute("INSERT INTO files (id,original_path,artist,title,bool_exists) VALUES (?,?,?,?,1)", (i, str(path), "Demo Artist", f"Track {i}"))
        conn.commit()
    return db, audio


def test_persistent_management_repeats_occurrences_and_audio_unchanged(case):
    db, audio = case
    before = [hashlib.sha256(p.read_bytes()).hexdigest() for p in audio]
    with mixtape.catalog(str(db), write=True) as conn:
        schema = schema_signature(conn)
        identity = get_database_identity(conn)
        mixtape.create(conn, "Drive", "A description")
        mixtape.add(conn, "Drive", identity, [1, 2, 1])
        first = mixtape.show(conn, "Drive")
        assert [e["file_id"] for e in first["entries"]] == [1, 2, 1]
        assert len({e["entry_id"] for e in first["entries"]}) == 3
        repeated_id = first["entries"][2]["entry_id"]
        mixtape.reorder(conn, "Drive", repeated_id, 1)
        assert [e["entry_id"] for e in mixtape.show(conn, "Drive")["entries"]][0] == repeated_id
        mixtape.duplicate(conn, "Drive", "Copy")
        original_entry = mixtape.show(conn, "Drive")["entries"][0]["entry_id"]
        mixtape.remove(conn, "Drive", original_entry)
        assert [e["position"] for e in mixtape.show(conn, "Drive")["entries"]] == [1, 2]
        assert [e["file_id"] for e in mixtape.show(conn, "Copy")["entries"]] == [1, 1, 2]
        assert len({e["entry_id"] for e in mixtape.show(conn, "Copy")["entries"]} & {e["entry_id"] for e in first["entries"]}) == 0
        mixtape.rename(conn, "Copy", "Renamed")
        assert {x["name"] for x in mixtape.list_mixtapes(conn)} == {"Drive", "Renamed"}
        with pytest.raises(sqlite3.IntegrityError):
            mixtape.rename(conn, "Drive", "Renamed")
        mixtape.delete(conn, "Renamed")
        assert conn.execute("SELECT count(*) FROM files").fetchone()[0] == 2
        assert schema_signature(conn) == schema
    with mixtape.catalog(str(db)) as conn:
        assert [e["file_id"] for e in mixtape.show(conn, "Drive")["entries"]] == [1, 2]
    assert [hashlib.sha256(p.read_bytes()).hexdigest() for p in audio] == before


def test_structural_validation_multidatabase_and_atomic_rejection(case):
    db, audio = case
    with mixtape.catalog(str(db), write=True) as conn:
        active = get_database_identity(conn)
        foreign = str(uuid4())
        manifest = {"schema": mixtape.SCHEMA, "name": "Mixed", "entries": [{"database_id": active, "file_id": 1}, {"database_id": foreign, "file_id": 1}]}
        assert mixtape.validate_manifest(manifest) is manifest
        with pytest.raises(ValueError, match="Foreign database"):
            mixtape.import_manifest(conn, manifest)
        assert mixtape.list_mixtapes(conn) == []
        assert conn.execute("SELECT count(*) FROM playlist_tracks").fetchone()[0] == 0
        with pytest.raises(ValueError, match="Unknown catalog"):
            mixtape.import_manifest(conn, {"schema": mixtape.SCHEMA, "name": "Unknown", "entries": [{"database_id": active, "file_id": 1}, {"database_id": active, "file_id": 999}]})
        assert mixtape.list_mixtapes(conn) == []
        mixtape.create(conn, "Existing")
        with pytest.raises(ValueError, match="Foreign database"):
            mixtape.add(conn, "Existing", foreign, [1])
        assert mixtape.show(conn, "Existing")["entries"] == []
    assert all(p.exists() for p in audio)


def test_roundtrip_manual_json_missing_audio_and_legacy_playlist(case, tmp_path):
    db, audio = case
    with mixtape.catalog(str(db), write=True) as conn:
        identity = get_database_identity(conn)
        data = {"schema": "pedro.mixtape.v1", "name": "Manual", "metadata": {"description": "Hand written"}, "entries": [{"database_id": identity, "file_id": 1}, {"database_id": identity, "file_id": 2}, {"database_id": identity, "file_id": 1}]}
        path = tmp_path / "manual.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        mixtape.import_manifest(conn, mixtape.load_manifest(path))
        assert mixtape.export_manifest(conn, "Manual") == data
        mixtape.import_manifest(conn, data, "Imported")
        assert mixtape.export_manifest(conn, "Imported")["entries"] == data["entries"]
        audio[0].unlink()
        assert [e["availability"] for e in mixtape.show(conn, "Manual")["entries"]] == ["missing_or_unreadable", "available", "missing_or_unreadable"]
        conn.execute("UPDATE files SET bool_exists=0 WHERE id=2")
        assert mixtape.show(conn, "Manual")["entries"][1]["availability"] == "not_in_library"
        legacy = validate_playlist({"schema": "pedro.playlist.v1", "database_id": identity, "tracks": [{"id": 2}]})
        assert resolve_track(legacy["tracks"][0], conn, database_id=identity)[0] is None


@pytest.mark.parametrize("change", ["schema", "database_id", "file_id", "path", "metadata"])
def test_rejects_malformed_or_unsupported_fields(change):
    entry = {"database_id": str(uuid4()), "file_id": 1}
    data = {"schema": mixtape.SCHEMA, "name": "X", "entries": [entry]}
    if change == "schema": data["schema"] = "other"
    elif change == "database_id": entry["database_id"] = "not-a-uuid"
    elif change == "file_id": entry["file_id"] = True
    elif change == "path": entry["path"] = "/tmp/foreign.wav"
    else: data["metadata"] = {"unsupported": "value"}
    with pytest.raises(ValueError): mixtape.validate_manifest(data)


def test_transaction_rollback_on_reorder_and_remove_failure(case, monkeypatch):
    db, _ = case
    with mixtape.catalog(str(db), write=True) as conn:
        mixtape.create(conn, "X")
        mixtape.add(conn, "X", get_database_identity(conn), [1, 2, 1])
        before = mixtape.show(conn, "X")
        def fail(conn, playlist_id, ids):
            conn.execute("DELETE FROM playlist_tracks WHERE id=?", (ids[0],))
            raise RuntimeError("injected failure")
        monkeypatch.setattr(mixtape, "_set_positions", fail)
        with pytest.raises(RuntimeError, match="injected"):
            mixtape.reorder(conn, "X", before["entries"][0]["entry_id"], 2)
        assert mixtape.show(conn, "X") == before
        with pytest.raises(RuntimeError, match="injected"):
            mixtape.remove(conn, "X", before["entries"][0]["entry_id"])
        assert mixtape.show(conn, "X") == before


def test_cli_commands_and_exclusive_export(case, tmp_path):
    db, audio = case
    config = tmp_path / "config" / "pedro"
    config.mkdir(parents=True)
    (config / "active_db.json").write_text(json.dumps({"db_path": str(db)}))
    env = dict(os.environ, XDG_CONFIG_HOME=str(config.parent), PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    def call(*args):
        return subprocess.run([sys.executable, "-m", "cli.main", "mixtape", *args], cwd=tmp_path, env=env, capture_output=True, text=True)
    with mixtape.catalog(str(db)) as conn: identity = get_database_identity(conn)
    assert call("create", "Demo", "--description", "Music").returncode == 0
    assert call("add", "Demo", "--database-id", identity, "--ids", "1,2,1").returncode == 0
    result = call("export", "Demo")
    assert result.returncode == 0
    assert [e["file_id"] for e in json.loads(result.stdout)["entries"]] == [1, 2, 1]
    outfile = tmp_path / "mix.json"
    assert call("export", "Demo", "--output", str(outfile)).returncode == 0
    saved = outfile.read_bytes()
    assert call("export", "Demo", "--output", str(outfile)).returncode != 0
    assert outfile.read_bytes() == saved
    assert call("import", str(outfile), "--name", "Again").returncode == 0
    assert call("validate", str(outfile)).returncode == 0
    shown = json.loads(call("show", "Again").stdout)
    assert len(shown["entries"]) == 3
    assert call("reorder", "Again", "--entry", str(shown["entries"][2]["entry_id"]), "--to-position", "1").returncode == 0
    assert call("remove", "Again", "--entry", str(shown["entries"][0]["entry_id"])).returncode == 0
    assert call("rename", "Again", "Renamed").returncode == 0
    assert call("duplicate", "Renamed", "Duplicated").returncode == 0
    assert len(json.loads(call("list").stdout)) == 3
    assert call("delete", "Renamed").returncode == 0
    assert len(json.loads(call("show", "Duplicated").stdout)["entries"]) == 2
    assert all(p.exists() for p in audio)


def test_two_databases_never_resolve_matching_numeric_foreign_id(case, tmp_path):
    db, audio = case
    other = tmp_path / "other.sqlite"
    with sqlite3.connect(other) as conn:
        initialize_schema(conn)
        conn.execute("INSERT INTO files (id, original_path, bool_exists) VALUES (1, ?, 1)", (str(audio[1]),))
        conn.commit()
    with mixtape.catalog(str(other)) as conn:
        foreign_id = get_database_identity(conn)
    with mixtape.catalog(str(db), write=True) as conn:
        assert get_database_identity(conn) != foreign_id
        mixtape.create(conn, "Safe")
        with pytest.raises(ValueError, match="Foreign database"):
            mixtape.add(conn, "Safe", foreign_id, [1])
        assert mixtape.show(conn, "Safe")["entries"] == []


def test_validate_cli_accepts_multidatabase_without_active_db(case, tmp_path):
    _, _ = case
    doc = {"schema": mixtape.SCHEMA, "name": "Mixed", "metadata": {"description": "manual"}, "entries": [{"database_id": str(uuid4()), "file_id": 1}, {"database_id": str(uuid4()), "file_id": 1}]}
    path = tmp_path / "mixed.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "empty-config"), PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    result = subprocess.run([sys.executable, "-m", "cli.main", "mixtape", "validate", str(path)], cwd=tmp_path, env=env, text=True, capture_output=True)
    assert result.returncode == 0
    assert json.loads(result.stdout)["entries"] == 2


def test_incompatible_database_is_not_rebuilt(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE unrelated (value TEXT)")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="valid Pedro database"):
        with mixtape.catalog(str(path), write=True):
            pass
    assert path.read_bytes() == before


def test_writes_reject_connection_without_foreign_keys(case):
    db, _ = case
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0
        with pytest.raises(RuntimeError, match="require foreign keys"):
            mixtape.create(conn, "Unsafe")
        assert conn.execute("SELECT count(*) FROM playlists").fetchone()[0] == 0


@pytest.mark.parametrize("payload", [
    '{"schema":"pedro.mixtape.v1","name":"A","name":"B","entries":[]}',
    '{"schema":"pedro.mixtape.v1","name":"A","entries":[],"metadata":{"description":NaN}}',
])
def test_rejects_ambiguous_or_nonstandard_json(tmp_path, payload):
    path = tmp_path / "invalid.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError):
        mixtape.load_manifest(path)

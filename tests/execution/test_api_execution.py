import json
import os
import sqlite3
import subprocess
import sys

from backend.execute_actions import create_execution_journal


def test_api_export_preview_and_apply_with_isolated_files(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    source = root / "song.wav"
    source.write_bytes(b"disposable audio")
    db = tmp_path / "test.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, artist TEXT, album TEXT, title TEXT, track TEXT, bitrate INTEGER, size_bytes INTEGER, sha256 TEXT, mark_delete INTEGER, quarantined_path TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        conn.execute("INSERT INTO files VALUES (1, ?, 'new', '', 'Artist', 'Album', 'Song', '1', 0, 16, NULL, 0, NULL, 1)", (str(source),))
        create_execution_journal(conn)
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps({"target_root": str(tmp_path / "out"), "layout": {"pattern": "{artist}/{album}/{title}.wav"}}))
    code = """
import json, sys
from starlette.requests import Request
from fastapi import HTTPException
import api
api.get_active_db_path=lambda: sys.argv[1]
request=Request({'type':'http','headers':[(b'origin',b'http://127.0.0.1:5173')]})
payload=api.ExecutionRequest(roots=[sys.argv[2]],export_preset=sys.argv[3])
p=api.execution_preview(payload,request)
try:
    api.execution_apply(payload,request)
    raise AssertionError('missing approval accepted')
except HTTPException as e:
    assert e.detail=='APPROVAL_REQUIRED'
payload.approval_hash='wrong'
try:
    api.execution_apply(payload,request)
    raise AssertionError('incorrect approval accepted')
except HTTPException as e:
    assert 'APPROVAL_HASH_MISMATCH' in e.detail
bad=Request({'type':'http','headers':[(b'origin',b'https://untrusted.example')]})
try:
    api.execution_preview(payload,bad)
    raise AssertionError('untrusted origin accepted')
except HTTPException as e:
    assert e.status_code==403
payload.approval_hash=p['plan_hash']
print(json.dumps(api.execution_apply(payload,request)))
"""
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-c", code, str(db), str(tmp_path), str(preset)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["counts"]["successful"] == 1
    assert source.read_bytes() == (tmp_path / "out" / "Artist" / "Album" / "Song.wav").read_bytes()


def test_api_permanent_delete_requires_both_confirmations(tmp_path):
    source = tmp_path / "song.wav"
    source.write_bytes(b"disposable audio")
    db = tmp_path / "test.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, delete_mode TEXT, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT)")
        conn.execute("INSERT INTO files VALUES (1, ?, 'new', '', 'permanent', 1)", (str(source),))
        conn.execute("INSERT INTO actions VALUES (1, 1, 'delete', ?, NULL, 'pending', NULL, NULL)", (str(source),))
        create_execution_journal(conn)
    code = """
import sys
from starlette.requests import Request
from fastapi import HTTPException
import api
api.get_active_db_path=lambda: sys.argv[1]
r=Request({'type':'http','headers':[]})
p=api.ExecutionRequest(roots=[sys.argv[2]])
p.approval_hash=api.execution_preview(p,r)['plan_hash']
for auth,confirmation in [(None,None),(p.approval_hash,'NO'),('wrong','DELETE')]:
    p.delete_authorization=auth; p.delete_confirmation=confirmation
    try: api.execution_apply(p,r); raise AssertionError('unconfirmed delete accepted')
    except HTTPException as e: assert e.detail=='PERMANENT_DELETE_AUTHORIZATION_REQUIRED'
"""
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-c", code, str(db), str(tmp_path)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert source.exists()


def test_mark_unmark_conflict_and_quarantine_workflow(tmp_path):
    source = tmp_path / "song.wav"
    source.write_bytes(b"disposable audio")
    quarantine = tmp_path / "quarantine"
    quarantine.mkdir()
    db = tmp_path / "test.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, original_path TEXT, lifecycle_state TEXT, last_update TEXT, delete_mode TEXT, mark_delete INTEGER, bool_exists INTEGER NOT NULL DEFAULT 1 CHECK (bool_exists IN (0,1)))")
        conn.execute("CREATE TABLE pedro_environment (id INTEGER PRIMARY KEY, database_id TEXT NOT NULL)")
        conn.execute("INSERT INTO pedro_environment VALUES (1, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')")
        conn.execute("CREATE TABLE actions (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT, src_path TEXT, dst_path TEXT, status TEXT, error TEXT, applied_at TEXT, created_at TEXT NOT NULL)")
        conn.execute("INSERT INTO files VALUES (1, ?, 'new', '', NULL, 0, 1)", (str(source),))
        conn.execute("INSERT INTO files VALUES (2, ?, 'new', '', NULL, 0, 1)", (str(tmp_path / "other.wav"),))
        conn.execute("INSERT INTO actions VALUES (10, 2, 'move', ?, ?, 'pending', NULL, NULL, 'x')", (str(tmp_path / "other.wav"), str(tmp_path / "other-target.wav")))
        create_execution_journal(conn)
    code = """
import sys,sqlite3
from starlette.requests import Request
from fastapi import HTTPException
import api
api.get_active_db_path=lambda: sys.argv[1]
conn=sqlite3.connect(sys.argv[1]); conn.row_factory=sqlite3.Row
r=Request({'type':'http','headers':[]})
api.update_file(1,api.FileUpdatePayload(mark_delete=True),conn)
api.update_file(1,api.FileUpdatePayload(mark_delete=True),conn)
assert conn.execute("select count(*) from actions where file_id=1 and status='pending'").fetchone()[0]==1
assert conn.execute('select action,status from actions where file_id=1').fetchone()[:]==('delete','pending')
assert conn.execute('select delete_mode from files where id=1').fetchone()[0]=='quarantine'
assert conn.execute('select action,status from actions where id=10').fetchone()[:]==('move','pending')
try: api.update_file(2,api.FileUpdatePayload(mark_delete=True),conn); raise AssertionError('conflict accepted')
except HTTPException as e: assert e.detail=='CONFLICTING_PENDING_ACTION'
assert conn.execute('select mark_delete from files where id=2').fetchone()[0]==0
conn.execute('update actions set status="export_pending" where id=10'); conn.commit()
try: api.update_file(2,api.FileUpdatePayload(mark_delete=True),conn); raise AssertionError('unresolved export conflict accepted')
except HTTPException as e: assert e.detail=='CONFLICTING_PENDING_ACTION'
conn.execute('update actions set status="cancelled" where id=10'); conn.commit()
p=api.ExecutionRequest(roots=[sys.argv[2],sys.argv[3]],quarantine_root=sys.argv[3])
old=api.execution_preview(p,r)['plan_hash']
api.update_file(1,api.FileUpdatePayload(mark_delete=False),conn)
assert conn.execute('select status from actions where file_id=1').fetchone()[0]=='cancelled'
api.update_file(1,api.FileUpdatePayload(mark_delete=True),conn)
p_before=api.execution_preview(p,r)['plan_hash']
api.plan_actions(api.PlanActionsRequest(file_ids=[1],delete_mode='permanent'),conn)
assert api.execution_preview(p,r)['plan_hash'] != p_before
api.plan_actions(api.PlanActionsRequest(file_ids=[1],delete_mode='quarantine'),conn)
p.approval_hash=old
try: api.execution_apply(p,r); raise AssertionError('stale plan accepted')
except HTTPException as e: assert 'APPROVAL_HASH_MISMATCH' in e.detail
p.approval_hash=api.execution_preview(p,r)['plan_hash']
assert api.execution_apply(p,r)['counts']['successful']==1
assert conn.execute('select operation,state from execution_journal').fetchone()[:]==('quarantine','success')
conn.close()
"""
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-c", code, str(db), str(tmp_path), str(quarantine)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not source.exists() and (quarantine / "1-song.wav").read_bytes() == b"disposable audio"

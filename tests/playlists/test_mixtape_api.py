import hashlib
import json
import sqlite3
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from test_api_playback_identity import runtime
from backend.playlists import mixtape


def request(runtime, method, path, body=None, identity=None):
    headers = {}
    if identity is not None:
        headers['X-Pedro-Database-Id'] = identity
    data = None if body is None else json.dumps(body).encode()
    if data is not None:
        headers['Content-Type'] = 'application/json'
    req = Request(runtime.base + path, data=data, headers=headers, method=method)
    try:
        response = urlopen(req, timeout=5)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.loads(response.read())


def test_mixtape_http_lifecycle_and_identity(runtime):
    first, second = runtime.first, runtime.second
    runtime.selector.write_text(str(first.db))
    identity = first.database_id
    hashes = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in first.paths.values() if p.exists()}
    def call(method, path, body=None):
        return request(runtime, method, path, body, identity)

    assert request(runtime, 'GET', '/mixtapes')[0] == 422
    assert request(runtime, 'GET', '/mixtapes', identity='bad')[0] == 400
    assert call('GET', '/mixtapes')[1]['mixtapes'] == []
    status, created = call('POST', '/mixtapes', {'name': 'Drive', 'description': 'night'})
    assert status == 201
    mid = created['id']
    route = f'/mixtapes/{mid}'
    assert call('POST', route + '/entries', {'database_id': identity, 'file_ids': [1, 5, 1]})[0] == 200
    status, detail = call('GET', route)
    assert status == 200
    entries = detail['entries']
    assert [x['file_id'] for x in entries] == [1, 5, 1]
    assert len({x['entry_id'] for x in entries}) == 3
    assert [x['availability'] for x in entries] == ['available', 'missing_or_unreadable', 'available']
    assert str(runtime.root) not in json.dumps(detail)
    assert call('PATCH', route + '/entries/' + str(entries[2]['entry_id']), {'position': 1})[0] == 200
    assert [x['entry_id'] for x in call('GET', route)[1]['entries']] == [entries[2]['entry_id'], entries[0]['entry_id'], entries[1]['entry_id']]
    assert call('PATCH', route, {'name': 'Renamed'})[0] == 200
    assert call('POST', '/mixtapes', {'name': 'Drive'})[0] == 201
    assert call('GET', route)[1]['name'] == 'Renamed'
    status, copied = call('POST', route + '/duplicate', {'name': 'Copy'})
    assert status == 201
    assert call('DELETE', route + '/entries/' + str(entries[0]['entry_id']))[0] == 200
    assert len(call('GET', f"/mixtapes/{copied['id']}")[1]['entries']) == 3
    status, manifest = call('GET', f"/mixtapes/{copied['id']}/export")
    assert status == 200 and str(runtime.root) not in json.dumps(manifest)
    assert [x['file_id'] for x in manifest['entries']] == [1, 1, 5]
    manifest['name'] = 'Imported'
    status, imported = call('POST', '/mixtapes/import', manifest)
    assert status == 201
    assert call('GET', f"/mixtapes/{imported['id']}/export")[1] == manifest
    mixed = dict(manifest, name='Foreign', entries=manifest['entries'] + [{'database_id': second.database_id, 'file_id': 1}])
    assert call('POST', '/mixtapes/import', mixed)[0] == 400
    assert 'Foreign' not in [x['name'] for x in call('GET', '/mixtapes')[1]['mixtapes']]
    assert call('POST', route + '/entries', {'database_id': second.database_id, 'file_ids': [1]})[0] == 400
    assert call('POST', route + '/entries', {'database_id': identity, 'file_ids': [1, 9999]})[0] == 400
    assert call('POST', route + '/entries', {'database_id': identity, 'file_ids': [True]})[0] == 422
    assert call('PATCH', route + '/entries/0', {'position': 1})[0] == 400
    assert call('PATCH', route + '/entries/1', {'position': 0})[0] == 422
    assert call('POST', '/mixtapes', {'name': 'x', 'path': '/tmp'})[0] == 422
    assert call('POST', '/mixtapes/import', {'schema': 'pedro.mixtape.v1', 'name': 'Bad', 'entries': [{'database_id': identity, 'file_id': True}]})[0] == 400
    runtime.selector.write_text(str(second.db))
    assert call('GET', route)[0] == 409
    assert call('DELETE', route)[0] == 409
    assert request(runtime, 'GET', '/mixtapes', identity=second.database_id)[1]['mixtapes'] == []
    runtime.selector.write_text(str(first.db))
    assert call('DELETE', f"/mixtapes/{copied['id']}")[0] == 200
    assert call('GET', f"/mixtapes/{copied['id']}")[0] == 404
    assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in hashes} == hashes


def test_transaction_rollback_and_identity_revalidation(runtime, monkeypatch):
    db = runtime.first.db
    with mixtape.catalog(str(db), write=True) as conn:
        identity = runtime.first.database_id
        created = mixtape.create(conn, 'Rollback API', expected_database_id=identity)
        mid = created['id']
        mixtape.add(conn, mid, identity, [1, 4], expected_database_id=identity)
        before = mixtape.show(conn, mid)['entries']
        def fail(*args):
            raise RuntimeError('injected failure')
        monkeypatch.setattr(mixtape, '_set_positions', fail)
        with pytest.raises(RuntimeError, match='injected'):
            mixtape.remove(conn, mid, before[0]['entry_id'], expected_database_id=identity)
        assert mixtape.show(conn, mid)['entries'] == before
        with pytest.raises(ValueError, match='DATABASE_IDENTITY_MISMATCH'):
            mixtape.delete(conn, mid, expected_database_id=runtime.second.database_id)
        assert mixtape.show(conn, mid)['id'] == mid


def test_http_write_failure_rolls_back_every_entry(runtime):
    runtime.selector.write_text(str(runtime.first.db))
    identity = runtime.first.database_id
    status, created = request(runtime, 'POST', '/mixtapes', {'name': 'HTTP rollback'}, identity)
    assert status == 201
    route = f"/mixtapes/{created['id']}"
    assert request(runtime, 'POST', route + '/entries', {'database_id': identity, 'file_ids': [1, 4]}, identity)[0] == 200
    before = request(runtime, 'GET', route, identity=identity)[1]['entries']
    with sqlite3.connect(runtime.first.db) as conn:
        conn.execute('UPDATE playlist_tracks SET position=? WHERE id=?', (mixtape.MAX_ID, before[1]['entry_id']))
    before = request(runtime, 'GET', route, identity=identity)[1]['entries']
    # Removing the first occurrence is followed by renumbering; the extreme
    # position makes renumbering fail after DELETE, requiring a rollback.
    assert request(runtime, 'DELETE', route + '/entries/' + str(before[0]['entry_id']), identity=identity)[0] == 400
    assert request(runtime, 'GET', route, identity=identity)[1]['entries'] == before

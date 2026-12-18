import json
import os
import socket
import sqlite3
import subprocess
import sys
import time

from contextlib import closing
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from backend.db_schema import initialize_schema
from backend.playlists.resolver import get_database_identity


def create_catalog(root, name):
    directory = root / name
    directory.mkdir()

    paths = {
        key: directory / f"{key}.mp3"
        for key in ("original", "moved", "reused", "missing")
    }

    for key, path in paths.items():
        if key != "missing":
            path.write_bytes(f"{name}:{key}".encode())

    db = directory / "catalog.sqlite"

    with closing(sqlite3.connect(db)) as conn:
        initialize_schema(conn)
        database_id = get_database_identity(conn)

        conn.executemany(
            """
            INSERT INTO files (
                id, original_path, bool_exists,
                artist, album_artist, album, title
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    track_id, str(paths[key]), exists,
                    "Test Artist", "Test Artist",
                    "Test Album", f"{name}:{key}",
                )
                for track_id, key, exists in (
                    (1, "original", 1),
                    (2, "moved", 1),
                    (3, "reused", 0),
                    (4, "reused", 1),
                    (5, "missing", 1),
                )
            ],
        )

        conn.commit()

    return SimpleNamespace(
        db=db,
        database_id=database_id,
        paths=paths,
    )


@pytest.fixture(scope="module")
def runtime(tmp_path_factory):
    root = tmp_path_factory.mktemp("api-playback")

    first = create_catalog(root, "first")
    second = create_catalog(root, "second")

    assert first.database_id != second.database_id

    selector = root / "active.txt"
    selector.write_text(str(first.db), encoding="utf-8")

    port_file = root / "port.txt"
    log_file = root / "server.log"

    code = """
import socket
import sys
from pathlib import Path

import uvicorn
import api

selector = Path(sys.argv[1])
port_file = Path(sys.argv[2])

api.get_active_db_path = lambda: selector.read_text(
    encoding="utf-8"
)

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen(128)

port_file.write_text(str(sock.getsockname()[1]))

config = uvicorn.Config(
    api.app,
    log_level="warning",
    lifespan="off",
)

uvicorn.Server(config).run(sockets=[sock])
"""

    env = dict(
        os.environ,
        XDG_CONFIG_HOME=str(root / "config"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    env.pop("MUSIC_DB", None)
    env.pop("PYTHONPATH", None)

    with log_file.open("wb") as log:
        process = subprocess.Popen(
            [
                sys.executable, "-c", code,
                str(selector), str(port_file),
            ],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )

        try:
            deadline = time.monotonic() + 20
            base = None

            while time.monotonic() < deadline:
                if process.poll() is not None:
                    pytest.fail(
                        log_file.read_text(errors="replace")
                    )

                if port_file.exists():
                    port = port_file.read_text().strip()

                    if port.isdigit():
                        candidate = f"http://127.0.0.1:{port}"

                        try:
                            with urlopen(
                                candidate + "/openapi.json",
                                timeout=1,
                            ) as response:
                                if response.status == 200:
                                    base = candidate
                                    break
                        except (URLError, TimeoutError):
                            pass

                time.sleep(0.1)

            assert base is not None, (
                "API startup timed out:\n"
                + log_file.read_text(errors="replace")
            )

            yield SimpleNamespace(
                root=root,
                first=first,
                second=second,
                selector=selector,
                base=base,
            )

        finally:
            process.terminate()

            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@pytest.fixture(autouse=True)
def preserve_catalogs(runtime):
    runtime.selector.write_text(
        str(runtime.first.db), encoding="utf-8"
    )

    snapshots = {
        catalog.db: catalog.db.read_bytes()
        for catalog in (runtime.first, runtime.second)
    }

    yield

    for path, original in snapshots.items():
        assert path.read_bytes() == original


def request(runtime, path, params=None, headers=None):
    url = runtime.base + path

    if params is not None:
        url += "?" + urlencode(params)

    req = Request(url, headers=headers or {})

    try:
        response = urlopen(req, timeout=10)
    except HTTPError as error:
        response = error

    with response:
        return (
            response.status,
            response.headers,
            response.read(),
        )


def audio(runtime, track_id, database_id=None, headers=None):
    params = (
        {"database_id": database_id}
        if database_id is not None
        else None
    )

    return request(
        runtime,
        f"/audio/{track_id}",
        params=params,
        headers=headers,
    )


def assert_error(result, status, detail):
    actual_status, headers, body = result

    assert actual_status == status
    assert headers["Content-Type"].startswith("application/json")
    assert json.loads(body)["detail"] == detail


@pytest.mark.parametrize(
    "track_id,key",
    [(1, "original"), (2, "moved"), (4, "reused")],
)
def test_matching_catalog(runtime, track_id, key):
    status, headers, body = audio(
        runtime, track_id, runtime.first.database_id
    )

    expected = runtime.first.paths[key].read_bytes()

    assert status == 200
    assert body == expected
    assert headers["Accept-Ranges"] == "bytes"
    assert int(headers["Content-Length"]) == len(expected)
    assert headers["Content-Type"].startswith("audio/")


@pytest.mark.parametrize(
    "range_header,start,end",
    [
        ("bytes=0-0", 0, 0),
        ("bytes=2-5", 2, 5),
        ("bytes=3-", 3, None),
        ("bytes=0-9999", 0, None),
    ],
)
def test_byte_ranges(runtime, range_header, start, end):
    expected = runtime.first.paths["original"].read_bytes()

    status, headers, body = audio(
        runtime, 1, runtime.first.database_id,
        headers={"Range": range_header},
    )

    if end is None:
        end = len(expected) - 1

    assert status == 206
    assert body == expected[start:end + 1]

    assert headers["Content-Range"] == (
        f"bytes {start}-{end}/{len(expected)}"
    )

    assert int(headers["Content-Length"]) == len(body)


@pytest.mark.parametrize(
    "range_header,detail",
    [
        ("invalid", "INVALID_RANGE"),
        ("bytes=9999-", "RANGE_NOT_SATISFIABLE"),
    ],
)
def test_existing_range_errors(runtime, range_header, detail):
    assert_error(
        audio(
            runtime, 1, runtime.first.database_id,
            headers={"Range": range_header},
        ),
        416,
        detail,
    )


@pytest.mark.parametrize("track_id", [1, 2, 3, 999])
def test_foreign_catalog(runtime, track_id):
    runtime.selector.write_text(
        str(runtime.second.db), encoding="utf-8"
    )

    assert_error(
        audio(runtime, track_id, runtime.first.database_id),
        409,
        {
            "code": 909,
            "error": "OUT_OF_SCOPE",
            "reason": "DATABASE_IDENTITY_MISMATCH",
            "message": (
                "The requested track belongs "
                "to a different catalog."
            ),
        },
    )


def test_switch_catalog(runtime):
    status, _, body = audio(
        runtime, 1, runtime.first.database_id
    )

    assert status == 200
    assert body == b"first:original"

    runtime.selector.write_text(
        str(runtime.second.db), encoding="utf-8"
    )

    status, _, body = audio(
        runtime, 1, runtime.second.database_id
    )

    assert status == 200
    assert body == b"second:original"

    runtime.selector.write_text(
        str(runtime.first.db), encoding="utf-8"
    )

    status, _, body = audio(
        runtime, 1, runtime.first.database_id
    )

    assert status == 200
    assert body == b"first:original"


@pytest.mark.parametrize(
    "database_id",
    [
        None,
        "",
        "not-a-uuid",
        "00000000-0000-0000-0000-000000000000",
        "550E8400-E29B-41D4-A716-446655440000",
    ],
)
def test_invalid_identity(runtime, database_id):
    assert_error(
        audio(runtime, 1, database_id),
        422,
        "INVALID_DATABASE_ID",
    )


@pytest.mark.parametrize(
    "track_id,detail",
    [
        (3, "FILE_NOT_FOUND"),
        (5, "FILE_MISSING_ON_DISK"),
        (999, "FILE_NOT_FOUND"),
        (9223372036854775808, "FILE_NOT_FOUND"),
    ],
)
def test_unavailable_tracks(runtime, track_id, detail):
    assert_error(
        audio(runtime, track_id, runtime.first.database_id),
        404,
        detail,
    )


def test_missing_database(runtime, tmp_path):
    missing = tmp_path / "must-not-be-created.sqlite"

    runtime.selector.write_text(
        str(missing), encoding="utf-8"
    )

    assert_error(
        audio(runtime, 1, runtime.first.database_id),
        503,
        "DATABASE_UNAVAILABLE",
    )

    assert not missing.exists()


@pytest.mark.parametrize(
    "corruption",
    ["schema", "identity", "version"],
)
def test_invalid_database(runtime, tmp_path, corruption):
    db = tmp_path / "invalid.sqlite"
    db.write_bytes(runtime.first.db.read_bytes())

    with closing(sqlite3.connect(db)) as conn:
        if corruption == "schema":
            conn.execute("CREATE TABLE unexpected (id INTEGER)")

        elif corruption == "identity":
            conn.execute(
                "UPDATE pedro_environment SET database_id = ?",
                ("invalid",),
            )

        else:
            conn.execute(
                "UPDATE pedro_environment SET schema_version = 7"
            )

        conn.commit()

    original = db.read_bytes()

    runtime.selector.write_text(str(db), encoding="utf-8")

    assert_error(
        audio(runtime, 1, runtime.first.database_id),
        503,
        "DATABASE_UNAVAILABLE",
    )

    assert db.read_bytes() == original


@pytest.mark.parametrize(
    "endpoint,params",
    [
        ("/files", {"artist": "Test Artist"}),
        (
            "/files/search",
            {"q": "Test Artist", "field": "artist"},
        ),
    ],
)
@pytest.mark.parametrize("catalog_name", ["first", "second"])
def test_originating_identity(
    runtime, endpoint, params, catalog_name
):
    catalog = getattr(runtime, catalog_name)

    runtime.selector.write_text(
        str(catalog.db), encoding="utf-8"
    )

    status, _, body = request(
        runtime, endpoint, params=params
    )

    assert status == 200

    rows = json.loads(body)

    assert len(rows) == 5
    assert {row["id"] for row in rows} == {1, 2, 3, 4, 5}

    assert all(
        row["database_id"] == catalog.database_id
        for row in rows
    )

    assert all(
        row["title"].startswith(catalog_name + ":")
        for row in rows
    )


def run_isolated_api(runtime, tmp_path, code):
    env = dict(
        os.environ,
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        PYTHONDONTWRITEBYTECODE="1",
    )

    env.pop("MUSIC_DB", None)
    env.pop("PYTHONPATH", None)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            str(runtime.first.db),
            runtime.first.database_id,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, (
        result.stdout + result.stderr
    )


def test_dependency_is_readonly(runtime, tmp_path):
    code = """
import sqlite3
import sys
import api

api.get_active_db_path = lambda: sys.argv[1]

dependency = api.get_playback_db()
conn = next(dependency)

try:
    assert conn.execute(
        "PRAGMA query_only"
    ).fetchone()[0] == 1

    # Disabling query_only must not make the
    # underlying mode=ro connection writable.
    conn.execute("PRAGMA query_only=OFF")

    try:
        conn.execute(
            "UPDATE files SET title = 'forbidden' WHERE id = 1"
        )
    except sqlite3.OperationalError as error:
        assert "readonly" in str(error).lower()
    else:
        raise AssertionError("Writable playback connection")

finally:
    dependency.close()
"""

    run_isolated_api(runtime, tmp_path, code)


@pytest.mark.parametrize("exceptional_exit", [False, True])
def test_dependency_closes_connection(
    runtime, tmp_path, exceptional_exit
):
    code = """
import sqlite3
import sys
import api

api.get_active_db_path = lambda: sys.argv[1]

dependency = api.get_playback_db()
conn = next(dependency)

assert conn.execute("SELECT 1").fetchone()[0] == 1
"""

    if exceptional_exit:
        code += """
try:
    dependency.throw(RuntimeError("Injected endpoint failure"))
except RuntimeError as error:
    assert str(error) == "Injected endpoint failure"
else:
    raise AssertionError("Injected exception swallowed")
"""
    else:
        code += """
try:
    next(dependency)
except StopIteration:
    pass
else:
    raise AssertionError("Dependency did not terminate")
"""

    code += """
try:
    conn.execute("SELECT 1")
except sqlite3.ProgrammingError as error:
    assert "closed" in str(error).lower()
else:
    raise AssertionError("Playback connection leaked")
"""

    run_isolated_api(runtime, tmp_path, code)


@pytest.mark.parametrize(
    "failure_point",
    ["get_database_identity", "resolve_database_path"],
)
def test_database_lookup_failure(
    runtime, tmp_path, failure_point
):
    code = """
import sqlite3
import sys
import api

from fastapi import HTTPException

api.get_active_db_path = lambda: sys.argv[1]

calls = []

def fail(*args, **kwargs):
    calls.append(True)
    raise sqlite3.OperationalError("Injected lookup failure")

dependency = api.get_playback_db()
conn = next(dependency)
"""

    code += f"\napi.{failure_point} = fail\n"

    code += """
try:
    api.stream_audio(
        file_id=1,
        database_id=sys.argv[2],
        range=None,
        conn=conn,
    )
except HTTPException as error:
    assert error.status_code == 500
    assert error.detail == "DATABASE_LOOKUP_FAILED"
else:
    raise AssertionError("Database lookup failure accepted")
finally:
    dependency.close()

assert len(calls) == 1
"""

    run_isolated_api(runtime, tmp_path, code)


def test_actual_track_relocation(runtime, tmp_path):
    catalog = create_catalog(tmp_path, "relocation")

    runtime.selector.write_text(
        str(catalog.db), encoding="utf-8"
    )

    original = catalog.paths["original"]
    expected = original.read_bytes()

    status, _, body = audio(
        runtime, 1, catalog.database_id
    )

    assert status == 200
    assert body == expected

    destination = original.with_name("relocated.mp3")

    assert not destination.exists()

    original.rename(destination)

    with closing(sqlite3.connect(catalog.db)) as conn:
        conn.execute(
            "UPDATE files SET original_path = ? WHERE id = 1",
            (str(destination),),
        )
        conn.commit()

        assert get_database_identity(conn) == catalog.database_id

    # A different file now occupies the old location.
    original.write_bytes(b"wrong recording at old path")

    snapshot = catalog.db.read_bytes()

    status, _, body = audio(
        runtime, 1, catalog.database_id
    )

    assert status == 200
    assert body == expected
    assert body != original.read_bytes()

    assert catalog.db.read_bytes() == snapshot
    assert destination.read_bytes() == expected

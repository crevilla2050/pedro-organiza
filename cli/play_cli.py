import shutil
import sqlite3
import subprocess
import sys

from contextlib import closing

from backend.db_state import get_active_db
from backend.playlists.contract import load_playlist
from backend.playlists import mixtape
from backend.playlists.resolver import get_database_identity
from backend.playlists.resolver import (
    open_catalog_readonly,
    resolve_track,
    validate_track_path,
)


def register_play_subparser(subparsers):
    parser = subparsers.add_parser(
        "play",
        help="Play local audio files (read-only)",
    )

    source = parser.add_mutually_exclusive_group(required=True)

    source.add_argument(
        "filename",
        nargs="?",
        help="Path to the audio file",
    )

    source.add_argument(
        "--file",
        metavar="PLAYLIST",
        help="Path to a Pedro JSON playlist",
    )

    source.add_argument("--mixtape", metavar="NAME", help="Play a stored Mixtape from the active catalog")

    parser.set_defaults(func=handle_play)


def open_playback_db():
    db_path = get_active_db()

    if db_path is None:
        return None

    return open_catalog_readonly(db_path)



def play_file(player, path, *, validate=None):
    command = [
        player,
        "-nodisp",
        "-autoexit",
        "-loglevel", "error",
        "-protocol_whitelist", "file",
        "-i", str(path),
    ]
    if validate is None:
        return subprocess.run(command, check=False).returncode
    process = subprocess.Popen(command)
    try:
        while True:
            try:
                return process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                validate()
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def play_playlist(player, playlist, conn=None):
    tracks = playlist["tracks"]

    total = len(tracks)
    played = 0
    skipped = 0
    failed = 0

    print(f"Playlist tracks: {total}", flush=True)

    for index, track in enumerate(tracks, start=1):
        prefix = f"[{index}/{total}]"

        path, warning = resolve_track(
            track,
            conn,
            database_id=playlist.get("database_id"),
        )

        if warning:
            print(
                f"{prefix} WARNING: {warning}",
                file=sys.stderr,
                flush=True,
            )

        if path is None:
            skipped += 1
            continue

        print(
            f"{prefix} Playing: {path.name}",
            flush=True,
        )

        result = play_file(player, path)

        if result < 0:
            return 128 - result

        if result != 0:
            failed += 1
            print(
                f"{prefix} WARNING: Playback failed. Skipping.",
                file=sys.stderr,
            )
            continue

        played += 1

    print("\nPlayback completed.")
    print(f"Tracks played:  {played}")
    print(f"Tracks skipped: {skipped}")
    print(f"Tracks failed:  {failed}")

    return 0 if played or total == 0 else 1



def play_mixtape(player, name):
    """Play a catalog-bound membership snapshot; never use supplied paths."""
    with mixtape.catalog(get_active_db()) as conn:
        snapshot = mixtape.show(conn, name)
    database_id = snapshot["database_id"]
    entries = snapshot["entries"]
    played = skipped = failed = 0

    def active_catalog():
        current_path = get_active_db()
        if not current_path:
            raise RuntimeError("Active catalog changed during playback")
        current = open_catalog_readonly(current_path)
        try:
            if get_database_identity(current) != database_id:
                raise RuntimeError("Active catalog changed during playback")
        except BaseException:
            current.close()
            raise
        return current

    def validate_catalog():
        with closing(active_catalog()):
            pass

    print(f"Mixtape tracks: {len(entries)}", flush=True)
    for index, entry in enumerate(entries, 1):
        with closing(active_catalog()) as current:
            path, warning = resolve_track({"id": entry["file_id"]}, current, database_id=database_id)
        prefix = f"[{index}/{len(entries)}]"
        if path is None:
            print(f"{prefix} WARNING: {warning or 'Catalog track unavailable'}", file=sys.stderr, flush=True)
            skipped += 1
            continue
        print(f"{prefix} Playing: {path.name}", flush=True)
        result = play_file(player, path, validate=validate_catalog)
        if result < 0:
            return 128 - result
        if result:
            failed += 1
            print(f"{prefix} WARNING: Playback failed. Skipping.", file=sys.stderr, flush=True)
        else:
            played += 1
    print(f"\nPlayback completed.\nTracks played:  {played}\nTracks skipped: {skipped}\nTracks failed:  {failed}")
    return 0 if played else 1


def handle_play(args):
    try:
        if getattr(args, "mixtape", None) is not None:
            player = shutil.which("ffplay")
            if not player:
                raise RuntimeError("FFplay is not installed or available in PATH")
            return play_mixtape(player, args.mixtape)
        if args.file is not None:
            playlist = load_playlist(args.file)
        else:
            path = validate_track_path(
                args.filename,
                require_absolute=False,
            )

        player = shutil.which("ffplay")

        if not player:
            raise RuntimeError(
                "FFplay is not installed or available in PATH"
            )

        if args.file is None:
            print(f"[1/1] Playing: {path.name}", flush=True)

            result = play_file(player, path)

            if result < 0:
                return 128 - result

            return result

        needs_db = (
            "database_id" in playlist
            and any(
                "id" in track
                for track in playlist["tracks"]
            )
        )

        conn = open_playback_db() if needs_db else None

        if conn is None:
            return play_playlist(player, playlist)

        with closing(conn):
            return play_playlist(player, playlist, conn)

    except KeyboardInterrupt:
        return 130

    except (
        OSError,
        RuntimeError,
        ValueError,
        sqlite3.Error,
    ) as error:
        print(f"Playback error: {error}", file=sys.stderr)
        return 2

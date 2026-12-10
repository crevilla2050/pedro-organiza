import shutil
import sqlite3
import subprocess
import sys

from contextlib import closing

from backend.db_state import get_active_db
from backend.playlists.contract import load_playlist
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

    parser.set_defaults(func=handle_play)


def open_playback_db():
    db_path = get_active_db()

    if db_path is None:
        return None

    return open_catalog_readonly(db_path)



def play_file(player, path):
    return subprocess.run(
        [
            player,
            "-nodisp",
            "-autoexit",
            "-loglevel", "error",
            "-protocol_whitelist", "file",
            "-i", str(path),
        ],
        check=False,
    ).returncode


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


def handle_play(args):
    try:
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

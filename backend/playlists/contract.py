import json
from pathlib import Path, PurePosixPath, PureWindowsPath


from backend.db_schema import validate_database_id


PLAYLIST_SCHEMA = "pedro.playlist.v1"


def validate_path_string(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")

    if "\\" in value:
        raise ValueError(f"{field} must use forward slashes")

    if "\x00" in value:
        raise ValueError(f"{field} contains a null character")


def validate_root(root):
    validate_path_string(root, "root")

    if not (
        PurePosixPath(root).is_absolute()
        or PureWindowsPath(root).is_absolute()
    ):
        raise ValueError("root must be an absolute path")

    if ".." in PurePosixPath(root).parts:
        raise ValueError("root must not contain '..'")


def validate_relative_path(path):
    validate_path_string(path, "path")

    posix = PurePosixPath(path)
    windows = PureWindowsPath(path)

    if posix.is_absolute() or windows.anchor:
        raise ValueError("path must be relative to root")

    if ".." in posix.parts:
        raise ValueError("path must not contain '..'")

    if not posix.parts:
        raise ValueError("path must identify a track")


def validate_playlist(data):
    if not isinstance(data, dict):
        raise ValueError("Playlist must be a JSON object")

    if data.get("schema") != PLAYLIST_SCHEMA:
        raise ValueError("Unsupported playlist schema")

    if "database_id" in data:
        try:
            validate_database_id(data["database_id"])
        except ValueError as error:
            raise ValueError(
                "Invalid playlist database_id"
            ) from error

    tracks = data.get("tracks")

    if not isinstance(tracks, list):
        raise ValueError("tracks must be an array")

    for index, track in enumerate(tracks, start=1):
        try:
            if not isinstance(track, dict):
                raise ValueError("Track must be a JSON object")

            has_id = "id" in track
            has_root = "root" in track
            has_path = "path" in track

            if has_id:
                track_id = track["id"]

                if type(track_id) is not int or track_id <= 0:
                    raise ValueError("id must be a positive integer")

            if has_root != has_path:
                raise ValueError("root and path must be supplied together")

            if has_root:
                validate_root(track["root"])
                validate_relative_path(track["path"])

            if not has_id and not has_path:
                raise ValueError("Track requires id or root/path")

        except ValueError as error:
            raise ValueError(f"Track {index}: {error}") from error

    return data


def load_playlist(filename):
    playlist_path = Path(filename).expanduser().resolve(strict=True)

    if not playlist_path.is_file():
        raise ValueError(f"Not a regular playlist file: {playlist_path}")

    with playlist_path.open("r", encoding="utf-8") as stream:
        data = json.load(stream)

    return validate_playlist(data)


def transcode_roots(playlist, mappings):
    from copy import deepcopy

    validate_playlist(playlist)

    replacements = {}

    for old_root, new_root in mappings:
        validate_root(old_root)
        validate_root(new_root)

        if old_root in replacements:
            raise ValueError(
                f"Duplicate root mapping: {old_root}"
            )

        replacements[old_root] = new_root

    result = deepcopy(playlist)
    changed = 0

    for track in result["tracks"]:
        root = track.get("root")

        if root in replacements:
            new_root = replacements[root]

            if root != new_root:
                track["root"] = new_root
                changed += 1

    validate_playlist(result)

    return result, changed

"""Deterministic playlist ID and range selection."""

import re


MAX_TRACK_ID = 9223372036854775807
DEFAULT_MAX_SELECTION = 1_000_000

_SELECTION_PATTERN = re.compile(
    r"([0-9]+)(?:\s*-\s*([0-9]+))?"
)


def parse_track_id(value):
    """Parse a positive SQLite-compatible track ID."""

    track_id = int(value)

    if not 1 <= track_id <= MAX_TRACK_ID:
        raise ValueError(f"Track ID out of range: {value}")

    return track_id


def parse_ids(selection, *, max_items=DEFAULT_MAX_SELECTION):
    """
    Parse comma-separated track IDs and inclusive ranges.

    Preserves order and repeated IDs.
    Supports ascending and descending ranges.
    Does not access the database or filesystem.
    """

    if not isinstance(selection, str) or not selection.strip():
        raise ValueError("ID selection must be a non-empty string")

    if type(max_items) is not int or max_items <= 0:
        raise ValueError("max_items must be a positive integer")

    result = []

    for index, token in enumerate(selection.split(","), start=1):
        token = token.strip()
        match = _SELECTION_PATTERN.fullmatch(token)

        if match is None:
            raise ValueError(
                f"Invalid ID selection at position {index}: {token!r}"
            )

        start = parse_track_id(match.group(1))

        if match.group(2) is None:
            end = start
        else:
            end = parse_track_id(match.group(2))

        count = abs(end - start) + 1

        if len(result) + count > max_items:
            raise ValueError(
                f"Selection exceeds maximum of {max_items} tracks"
            )

        step = 1 if end >= start else -1

        result.extend(range(start, end + step, step))

    return result

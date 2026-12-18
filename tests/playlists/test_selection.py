import argparse

import pytest

from backend.playlists.selection import (
    MAX_TRACK_ID,
    parse_ids,
)


@pytest.mark.parametrize(
    "selection, expected",
    [
        ("1", [1]),
        ("1,2,4,6", [1, 2, 4, 6]),
        ("1-5", [1, 2, 3, 4, 5]),
        ("1-3,7-9,14", [1, 2, 3, 7, 8, 9, 14]),
        ("1-3, 7, 12", [1, 2, 3, 7, 12]),
        (" 1 , 2 , 3 ", [1, 2, 3]),
        ("1 - 3", [1, 2, 3]),
        ("5-1", [5, 4, 3, 2, 1]),
        ("3-3", [3]),
        ("1,2,1", [1, 2, 1]),
        ("1-3,2-4", [1, 2, 3, 2, 3, 4]),
        ("001,002", [1, 2]),
        (str(MAX_TRACK_ID), [MAX_TRACK_ID]),
    ],
)
def test_valid_selection(selection, expected):
    assert parse_ids(selection) == expected


@pytest.mark.parametrize(
    "selection",
    [
        "",
        " ",
        None,
        123,
        [],
        "0",
        "-5",
        "+5",
        "1,,3",
        ",1",
        "1,",
        "1-",
        "1--3",
        "1-2-3",
        "abc",
        "1,abc",
        "1.5",
        "1 2",
        "0-5",
        "5-0",
        str(MAX_TRACK_ID + 1),
        "1-9223372036854775808",
        "1;2",
        "1e3",
    ],
)
def test_invalid_selection(selection):
    with pytest.raises(ValueError):
        parse_ids(selection)


def test_selection_limit():
    assert parse_ids("1-5", max_items=5) == [1, 2, 3, 4, 5]

    with pytest.raises(ValueError):
        parse_ids("1-6", max_items=5)


def test_combined_selection_limit():
    with pytest.raises(ValueError):
        parse_ids("1-3,5-7", max_items=5)


def test_huge_range_rejected_before_expansion():
    with pytest.raises(ValueError):
        parse_ids(f"1-{MAX_TRACK_ID}")


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, None])
def test_invalid_limit(limit):
    with pytest.raises(ValueError):
        parse_ids("1", max_items=limit)


def test_unquoted_cli_selection():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ids", nargs="+", required=True)

    args = parser.parse_args(
        ["--ids", "1-5,", "7-12,", "14,", "15"]
    )

    assert parse_ids(" ".join(args.ids)) == [
        1, 2, 3, 4, 5,
        7, 8, 9, 10, 11, 12,
        14, 15,
    ]


def test_quoted_cli_selection():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ids", nargs="+", required=True)

    args = parser.parse_args(
        ["--ids", "1-3, 7, 12"]
    )

    assert parse_ids(" ".join(args.ids)) == [1, 2, 3, 7, 12]

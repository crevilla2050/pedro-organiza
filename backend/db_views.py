"""Read-only assertions for authoritative alias views."""

import sqlite3

from backend.db_schema import initialize_schema


def ensure_alias_views(c):
    """Require the authoritative alias views without creating them."""

    query = """
        SELECT name, sql
        FROM sqlite_master
        WHERE type = 'view'
        AND name GLOB 'alias_*'
        ORDER BY name
    """

    reference = sqlite3.connect(":memory:")

    try:
        initialize_schema(reference)

        expected = tuple(
            tuple(row)
            for row in reference.execute(query)
        )

    finally:
        reference.close()

    actual = tuple(
        tuple(row)
        for row in c.execute(query)
    )

    if actual != expected:
        raise RuntimeError(
            "Alias views differ from the authoritative schema"
        )
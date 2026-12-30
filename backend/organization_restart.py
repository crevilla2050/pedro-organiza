"""Controlled replacement of unfinished organization runs."""

from contextlib import contextmanager

from backend import lock_service
from backend.db_schema import validate_database_id, validate_schema


class RestartError(RuntimeError):
    pass


def inspect_predecessor(conn, run_id):
    """Validate restart eligibility without changing catalog state."""

    lock_service.require_owned("workstation-scan")
    lock_service.require_owned("apply")

    run_id = validate_database_id(run_id)

    if not conn.in_transaction:
        raise RestartError("TRANSACTION_REQUIRED")

    validate_schema(conn)

    row = conn.execute(
        """
        SELECT r.database_id, r.scan_uuid,
               r.proposal_sha256, r.before_dex_identity,
               e.database_id, e.last_scan_uuid
        FROM organization_runs r
        CROSS JOIN pedro_environment e
        WHERE r.run_uuid=? AND e.id=1
        """,
        (run_id,),
    ).fetchone()

    if row is None:
        raise RestartError("RUN_NOT_FOUND")

    if row[0] != row[4]:
        raise RestartError("DATABASE_IDENTITY_CHANGED")

    if row[1] != row[5]:
        raise RestartError("CATALOG_CHANGED")

    operations = conn.execute(
        """
        SELECT o.operation_uuid, o.ordinal,
               o.action_id, a.status
        FROM organization_operations o
        LEFT JOIN actions a ON a.id=o.action_id
        WHERE o.run_uuid=?
        ORDER BY o.ordinal
        """,
        (run_id,),
    ).fetchall()

    if not operations:
        raise RestartError("EMPTY_PREDECESSOR")

    for ordinal, operation in enumerate(operations):
        if operation[1] != ordinal:
            raise RestartError("INVALID_OPERATION_SEQUENCE")

        if operation[3] != "binding_pending":
            raise RestartError("PREDECESSOR_NOT_PENDING")

    journal = conn.execute(
        """
        SELECT 1
        FROM execution_journal j
        JOIN organization_operations o
          ON o.action_id=j.action_id
        WHERE o.run_uuid=?
        LIMIT 1
        """,
        (run_id,),
    ).fetchone()

    if journal is not None:
        raise RestartError("EXECUTION_HISTORY_PRESENT")

    unrelated = conn.execute(
        """
        SELECT 1
        FROM actions a
        WHERE a.status IN ('pending', 'export_pending')
           OR (
               a.status='binding_pending'
               AND NOT EXISTS (
                   SELECT 1
                   FROM organization_operations o
                   WHERE o.action_id=a.id
                     AND o.run_uuid=?
               )
           )
        LIMIT 1
        """,
        (run_id,),
    ).fetchone()

    if unrelated:
        raise RestartError("UNRELATED_PENDING_ACTIONS")

    return {
        "run_id": run_id,
        "database_id": row[0],
        "scan_uuid": row[1],
        "proposal_sha256": row[2],
        "before_dex_identity": row[3],
        "operation_count": len(operations),
        "restart_eligible": True,
        "execution_authorized": False,
    }


@contextmanager
def replacing_predecessor(
    conn, *, predecessor, replacement, replacement_scan_uuid,
    expected_proposal_sha256,
):
    """Supersede only within an existing ingestion transaction."""

    replacement = validate_database_id(replacement)
    replacement_scan_uuid = validate_database_id(
        replacement_scan_uuid
    )

    previous = inspect_predecessor(conn, predecessor)

    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RestartError("FOREIGN_KEYS_REQUIRED")

    if replacement == predecessor:
        raise RestartError("REPLACEMENT_ID_REUSED")

    if replacement_scan_uuid == previous["scan_uuid"]:
        raise RestartError("SCAN_ID_REUSED")

    if previous["proposal_sha256"] != expected_proposal_sha256:
        raise RestartError("PREDECESSOR_CHANGED")

    if conn.execute(
        "SELECT 1 FROM organization_runs "
        "WHERE run_uuid=? OR scan_uuid=?",
        (replacement, replacement_scan_uuid),
    ).fetchone():
        raise RestartError("REPLACEMENT_ALREADY_EXISTS")

    conn.execute("SAVEPOINT organization_restart")

    try:
        changed = conn.execute(
            """
            UPDATE actions
               SET status='superseded'
             WHERE status='binding_pending'
               AND id IN (
                   SELECT action_id
                   FROM organization_operations
                   WHERE run_uuid=?
               )
            """,
            (predecessor,),
        ).rowcount

        if changed != previous["operation_count"]:
            raise RestartError("SUPERSESSION_COUNT_MISMATCH")

        yield previous

        row = conn.execute(
            """
            SELECT database_id, scan_uuid
            FROM organization_runs
            WHERE run_uuid=?
            """,
            (replacement,),
        ).fetchone()

        if (
            row is None
            or row[0] != previous["database_id"]
            or row[1] != replacement_scan_uuid
        ):
            raise RestartError("REPLACEMENT_NOT_BOUND")

        total, pending = conn.execute(
            """
            SELECT COUNT(*),
                   COUNT(CASE
                       WHEN a.status='binding_pending'
                       THEN 1 END)
            FROM organization_operations o
            LEFT JOIN actions a ON a.id=o.action_id
            WHERE o.run_uuid=?
            """,
            (replacement,),
        ).fetchone()

        if total < 1 or total != pending:
            raise RestartError("REPLACEMENT_INCOMPLETE")

        retained = conn.execute(
            """
            SELECT COUNT(*)
            FROM organization_operations o
            JOIN actions a ON a.id=o.action_id
            WHERE o.run_uuid=?
              AND a.status='superseded'
            """,
            (predecessor,),
        ).fetchone()[0]

        if retained != previous["operation_count"]:
            raise RestartError("PREDECESSOR_HISTORY_CHANGED")

        conn.execute("RELEASE SAVEPOINT organization_restart")

    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT organization_restart")
        conn.execute("RELEASE SAVEPOINT organization_restart")
        raise

"""Read-only inspection of interrupted organization runs."""

from contextlib import closing
from pathlib import Path
import sqlite3
import stat

from backend import organization_local
from backend import lock_service
from backend import scan_receipt
from backend.db_schema import validate_database_id, validate_schema



from contextlib import contextmanager


@contextmanager
def _organization_locks():
    """Hold both coordination locks in canonical order."""
    outer = lock_service.acquire_lock("workstation-scan")
    try:
        inner = lock_service.acquire_lock("apply")
        try:
            yield
        finally:
            lock_service.release_lock(inner)
    finally:
        lock_service.release_lock(outer)


def inspect_run(
    config, database, run_id,
    *, source_root=None, destination_root=None,
    revalidate=False,
    review_missing=False,
):
    """Inspect an organization run without granting authority."""
    with _organization_locks():
        return _inspect_locked(
            config,
            database,
            run_id,
            source_root=source_root,
            destination_root=destination_root,
            revalidate=revalidate,
            review_missing=review_missing,
        )


def _inspect_locked(
    config, database, run_id,
    *, source_root=None, destination_root=None,
    revalidate=False,
    review_missing=False,
):
    lock_service.require_owned("workstation-scan")
    lock_service.require_owned("apply")

    run_id = validate_database_id(run_id)
    database = Path(database)

    if not database.is_absolute():
        raise ValueError("INVALID_DATABASE_PATH")

    def result(state, **details):
        return {
            "run_id": run_id,
            "state": state,
            "execution_authorized": False,
            **details,
        }

    try:
        scan_receipt.pending_path().lstat()
    except FileNotFoundError:
        pass
    else:
        return result("SCAN_RECOVERY_REQUIRED")

    if (
        database.resolve(strict=True) != database
        or not stat.S_ISREG(database.lstat().st_mode)
    ):
        raise ValueError("UNSAFE_DATABASE_PATH")

    uri = database.as_uri() + "?mode=ro"

    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        validate_schema(conn)

        row = conn.execute(
            """
            SELECT database_id, scan_uuid, proposal_sha256
            FROM organization_runs
            WHERE run_uuid = ?
            """,
            (run_id,),
        ).fetchone()

        if row is None:
            return result("RUN_NOT_FOUND")

        database_id, scan_uuid, proposal_hash = row

        actual_id = conn.execute(
            "SELECT database_id "
            "FROM pedro_environment WHERE id=1"
        ).fetchone()

        if actual_id != (database_id,):
            return result("EVIDENCE_MISMATCH")

        count = conn.execute(
            "SELECT COUNT(*) "
            "FROM organization_operations "
            "WHERE run_uuid=?",
            (run_id,),
        ).fetchone()[0]

    details = {
        "database_id": database_id,
        "scan_uuid": scan_uuid,
        "operation_count": count,
    }

    try:
        evidence = organization_local.read_verified(
            config, run_id
        )
    except FileNotFoundError:
        if not (review_missing and revalidate):
            return result("EVIDENCE_MISSING", **details)
        evidence = None
    except (ValueError, TypeError, UnicodeError):
        return result("EVIDENCE_MISMATCH", **details)

    expected = {
        "database": str(database),
        "database_id": database_id,
        "scan_uuid": scan_uuid,
        "proposal_sha256": proposal_hash,
        "operation_count": count,
    }

    if evidence is not None and any(
        evidence.get(key) != value
        for key, value in expected.items()
    ):
        return result("EVIDENCE_MISMATCH", **details)

    if not revalidate:
        return result(
            "REVERIFICATION_REQUIRED",
            **details,
        )

    if not source_root or not destination_root:
        raise ValueError("ROOTS_REQUIRED")

    from backend.dennis_bridge import DennisCLI
    from backend.organization_binding import inspect_binding
    from backend.preview_service import build_execution_plan
    from backend.capacity import capacity_report
    from backend.organization_history import _private_dir

    source = Path(source_root)
    destination = Path(destination_root)

    history = _private_dir(
        Path(config) / "organization-history"
    )

    run = _private_dir(history / run_id)
    before = run / "before.dex"

    before_info = before.lstat()

    if not stat.S_ISREG(before_info.st_mode):
        raise ValueError("UNSAFE_BEFORE_DEX")

    with closing(
        sqlite3.connect(uri, uri=True)
    ) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        current_scan = conn.execute(
            "SELECT last_scan_uuid "
            "FROM pedro_environment WHERE id=1"
        ).fetchone()

        if current_scan != (scan_uuid,):
            return result("CATALOG_CHANGED", **details)

        inspected = inspect_binding(
            conn,
            run_uuid=run_id,
            before_dex=str(before),
            source_root=str(source),
            destination_root=str(destination),
            dennis=DennisCLI(),
        )

        if (
            inspected["database_id"] != database_id
            or inspected["scan_uuid"] != scan_uuid
            or inspected["run_uuid"] != run_id
            or inspected["operation_count"] != count
        ):
            return result("EVIDENCE_MISMATCH", **details)

    roots = [str(source), str(destination)]

    rebuilt = build_execution_plan(
        str(database),
        roots,
        binding_run_uuid=run_id,
    )

    if (
        evidence is not None
        and rebuilt["plan_hash"]
        != evidence.get("executor_plan_hash")
    ):
        return result("PLAN_CHANGED", **details)

    capacity_report(
        rebuilt["plan"]["actions"],
        roots,
        enforce=True,
    )

    if evidence is None:
        return result(
            "FRESH_APPROVAL_REQUIRED",
            **details,
            proposal_sha256=proposal_hash,
            executor_plan_hash=rebuilt["plan_hash"],
            plan=rebuilt["plan"],
            capacity=rebuilt["capacity"],
        )

    return result(
        "BINDING_REVERIFIED",
        **details,
        proposal_sha256=proposal_hash,
        executor_plan_hash=rebuilt["plan_hash"],
        plan=rebuilt["plan"],
        capacity=rebuilt["capacity"],
    )



def approve_recovered(
    config, database, run_id, **kwargs
):
    """Reconcile a reviewed operation under both locks."""
    with _organization_locks():
        return _approve_recovered_locked(
            config, database, run_id, **kwargs
        )


def approve_active_recovered(
    run_id,
    *,
    expected_database_id,
    expected_scan_uuid,
    expected_proposal_sha256,
    expected_executor_plan_hash,
    explicitly_approved,
):
    """Resolve the active catalog and roots inside the lock scope."""
    from backend import db_state
    from backend.paths import BASE_CONFIG_DIR
    from backend.playlists.resolver import open_catalog_readonly

    if explicitly_approved is not True:
        raise ValueError("EXPLICIT_APPROVAL_REQUIRED")

    run_id = validate_database_id(run_id)

    with _organization_locks():
        scan_receipt.require_clear()

        active = db_state.get_active_db()

        if active is None:
            raise ValueError("NO_ACTIVE_CATALOG")

        database = Path(active)

        if (
            database.resolve(strict=True) != database
            or not stat.S_ISREG(database.lstat().st_mode)
        ):
            raise ValueError("UNSAFE_DATABASE_PATH")

        with closing(open_catalog_readonly(active)) as conn:
            conn.execute("BEGIN")

            row = conn.execute(
                """
                SELECT database_id, last_scan_uuid,
                       source_root, library_root
                FROM pedro_environment
                WHERE id=1
                """
            ).fetchone()

            if not row or not row[2] or not row[3]:
                raise ValueError("LIBRARY_ROOTS_UNAVAILABLE")

            if (
                row[0] != expected_database_id
                or row[1] != expected_scan_uuid
            ):
                raise ValueError("RECOVERY_CATALOG_CHANGED")

        return _approve_recovered_locked(
            BASE_CONFIG_DIR,
            database,
            run_id,
            source_root=row[2],
            destination_root=row[3],
            expected_database_id=expected_database_id,
            expected_scan_uuid=expected_scan_uuid,
            expected_proposal_sha256=expected_proposal_sha256,
            expected_executor_plan_hash=expected_executor_plan_hash,
            explicitly_approved=explicitly_approved,
        )


def _approve_recovered_locked(
    config,
    database,
    run_id,
    *,
    source_root,
    destination_root,
    expected_database_id,
    expected_scan_uuid,
    expected_proposal_sha256,
    expected_executor_plan_hash,
    explicitly_approved,
):
    """Record fresh approval evidence after locked revalidation.

    This operation never performs ingestion or physical execution.
    """

    if explicitly_approved is not True:
        raise ValueError("EXPLICIT_APPROVAL_REQUIRED")

    run_id = validate_database_id(run_id)
    expected_database_id = validate_database_id(
        expected_database_id
    )
    expected_scan_uuid = validate_database_id(
        expected_scan_uuid
    )

    database = Path(database)

    lock_service.require_owned("workstation-scan")
    lock_service.require_owned("apply")

    reviewed = _inspect_locked(
        config,
        database,
        run_id,
        source_root=source_root,
        destination_root=destination_root,
        revalidate=True,
        review_missing=True,
    )

    if reviewed["state"] != "FRESH_APPROVAL_REQUIRED":
        raise ValueError("RECOVERY_APPROVAL_UNAVAILABLE")

    expected = {
        "database_id": expected_database_id,
        "scan_uuid": expected_scan_uuid,
        "proposal_sha256": expected_proposal_sha256,
        "executor_plan_hash": expected_executor_plan_hash,
    }

    if any(
        reviewed.get(key) != value
        for key, value in expected.items()
    ):
        raise ValueError("RECOVERY_REVIEW_CHANGED")

    uri = database.as_uri() + "?mode=ro"

    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        validate_schema(conn)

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

        if journal:
            raise ValueError("EXECUTION_HISTORY_PRESENT")

        unresolved = conn.execute(
            """
            SELECT 1 FROM execution_journal
            WHERE state IN ('intent', 'unresolved')
            LIMIT 1
            """
        ).fetchone()

        if unresolved:
            raise ValueError("EXECUTION_RECOVERY_REQUIRED")

        current = conn.execute(
            """
            SELECT database_id, last_scan_uuid
            FROM pedro_environment
            WHERE id=1
            """
        ).fetchone()

        if current != (expected_database_id, expected_scan_uuid):
            raise ValueError("RECOVERY_CATALOG_CHANGED")

        evidence = organization_local.store_verified(
            config,
            run_id=run_id,
            database_id=reviewed["database_id"],
            scan_uuid=reviewed["scan_uuid"],
            database=database,
            proposal_sha256=reviewed["proposal_sha256"],
            executor_plan_hash=reviewed["executor_plan_hash"],
            operation_count=reviewed["operation_count"],
        )

    return {
        "status": "ok",
        "mode": "reconciled",
        "run_id": run_id,
        "database_id": evidence["database_id"],
        "scan_uuid": evidence["scan_uuid"],
        "operation_count": evidence["operation_count"],
        "executor_plan_hash": evidence["executor_plan_hash"],
        "execution_authorized": False,
    }


def discover_active_run(*, review_run_id=None):
    """Discover pending organization or explicitly review its plan."""

    if review_run_id is not None:
        review_run_id = validate_database_id(review_run_id)
    from backend import db_state
    from backend.paths import BASE_CONFIG_DIR
    from backend.playlists.resolver import open_catalog_readonly

    def result(state, **details):
        return {
            "state": state,
            "execution_authorized": False,
            **details,
        }

    with _organization_locks():
        try:
            scan_receipt.pending_path().lstat()
        except FileNotFoundError:
            pass
        else:
            return result("SCAN_RECOVERY_REQUIRED")

        active = db_state.get_active_db()

        if active is None:
            return result("NO_ACTIVE_CATALOG")

        database = Path(active)

        if (
            database.resolve(strict=True) != database
            or not stat.S_ISREG(database.lstat().st_mode)
        ):
            raise ValueError("UNSAFE_DATABASE_PATH")

        with closing(open_catalog_readonly(active)) as conn:
            conn.execute("BEGIN")

            copy = conn.execute("""
                SELECT r.run_uuid, COUNT(*), COUNT(j.id),
                    SUM(CASE WHEN j.state='success' AND a.status='applied' THEN 1 ELSE 0 END)
                FROM organization_runs r JOIN pedro_environment e
                  ON e.database_id=r.database_id AND e.last_scan_uuid=r.scan_uuid
                JOIN organization_operations o ON o.run_uuid=r.run_uuid
                JOIN actions a ON a.id=o.action_id
                LEFT JOIN execution_journal j ON j.action_id=a.id AND j.operation='copy'
                WHERE e.id=1 GROUP BY r.run_uuid HAVING COUNT(j.id)>0
            """).fetchone()
            if copy:
                run_id = validate_database_id(copy[0])
                if copy[1] != copy[3]:
                    return result("EXECUTION_RECOVERY_REQUIRED", run_id=run_id)
                if not (Path(BASE_CONFIG_DIR)/"organization-history"/run_id/"after.dex").is_file():
                    return result("COPY_EVIDENCE_PENDING", run_id=run_id)

            unresolved = conn.execute(
                """
                SELECT 1 FROM execution_journal
                WHERE state IN ('intent', 'unresolved')
                LIMIT 1
                """
            ).fetchone()

            if unresolved:
                return result("EXECUTION_RECOVERY_REQUIRED")

            runs = conn.execute(
                """
                SELECT DISTINCT o.run_uuid
                FROM organization_operations o
                JOIN actions a ON a.id=o.action_id
                WHERE a.status='binding_pending'
                ORDER BY o.run_uuid
                LIMIT 2
                """
            ).fetchall()

            if not runs:
                return result("NO_PENDING_RUN")

            if len(runs) != 1:
                return result("MULTIPLE_PENDING_RUNS")

            run_id = validate_database_id(runs[0][0])

            if review_run_id is not None and review_run_id != run_id:
                return result("RUN_CHANGED")

            execution = conn.execute(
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

            if execution:
                return result(
                    "EXECUTION_RECOVERY_REQUIRED",
                    run_id=run_id,
                )

            current = conn.execute(
                """
                SELECT r.database_id, r.scan_uuid,
                       e.database_id, e.last_scan_uuid
                FROM organization_runs r
                CROSS JOIN pedro_environment e
                WHERE r.run_uuid=? AND e.id=1
                """,
                (run_id,),
            ).fetchone()

            if (
                current is None
                or current[0] != current[2]
                or current[1] != current[3]
            ):
                return result(
                    "CATALOG_CHANGED",
                    run_id=run_id,
                )

            if review_run_id is not None:
                roots = conn.execute(
                    """
                    SELECT source_root, library_root
                    FROM pedro_environment
                    WHERE id=1
                    """
                ).fetchone()

                if not roots or not roots[0] or not roots[1]:
                    return result(
                        "LIBRARY_ROOTS_UNAVAILABLE",
                        run_id=run_id,
                    )

        if review_run_id is not None:
            return _inspect_locked(
                BASE_CONFIG_DIR,
                database,
                run_id,
                source_root=roots[0],
                destination_root=roots[1],
                revalidate=True,
                review_missing=True,
            )

        return _inspect_locked(
            BASE_CONFIG_DIR,
            database,
            run_id,
            revalidate=False,
        )

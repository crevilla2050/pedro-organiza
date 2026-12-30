# cli/main.py

import argparse
import sqlite3
import os
import json
import sys

from backend.i18n.messages import msg
from cli.genres import register_genres_commands, handle_genres
from cli.export_cli import register_export_subparser
from cli.play_cli import register_play_subparser
from cli.validate_cli import register_validate_subparser
from cli.mixtape_cli import register_mixtape_subparser

from backend.db_state import set_active_db, get_active_db, clear_active_db
from backend.startup_service import inspect_pedro_db
from backend.diagnostics import write_diagnostic_report
from backend.dupe_service import suggest_primary

import importlib.metadata

def main():
    parser = argparse.ArgumentParser(
        prog="pedro",
        description="Pedro Organiza — deterministic music library management",
        epilog="""
            Examples:

            pedro db set music.db
            pedro analyze --src ~/Downloads --lib ~/Music
            pedro preview
            pedro apply --dry-run
            """
    )

    parser.add_argument(
        "--lang",
        default="en",
        help="Override UI language (en, es, de)"
    )

    parser.add_argument(
        "--raw",
        action="store_true",
        help="Raw (non-localized) output"
    )

    parser.add_argument(
        "--diagnostic-file",
        help="Write diagnostic report to file (optional path)"
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True
    )

    subparsers.add_parser(
        "version",
        help="Show Pedro version"
    )

    test_parser = subparsers.add_parser("test", help="Run installed Pedro test scripts")
    test_parser.add_argument("--verbose", action="store_true")
    test_parser.add_argument("--only")
    test_parser.add_argument("--fail-fast", action="store_true")

    migration = subparsers.add_parser("migrate", help="Validate catalog schema")
    migration_options = migration.add_mutually_exclusive_group()
    migration_options.add_argument("--upgrade-v8", action="store_true",
                                   help="Explicitly upgrade the active v8 catalog to v9")
    migration_options.add_argument("--upgrade-v9", action="store_true",
                                   help="Explicitly upgrade the active v9 catalog to v10")

    subparsers.add_parser(
        "doctor",
        help="Run Pedro system health checks"
    )

    dennis_parser = subparsers.add_parser("dennis", help="Validate, invert and package generic plans with the configured Dennis CLI")
    dennis_sub = dennis_parser.add_subparsers(dest="dennis_action", required=True)
    dennis_plan = dennis_sub.add_parser("plan", help="Translate the current authorized preview")
    dennis_plan.add_argument("--root", action="append", required=True)
    dennis_plan.add_argument("--archive-root")
    dennis_plan.add_argument("--quarantine-root")
    for command in ("validate", "invert"):
        dennis_sub.add_parser(command).add_argument("plan")
    reconcile = dennis_sub.add_parser("reconcile", help="Classify recovery evidence without modifying files")
    reconcile.add_argument("inverse")
    reconcile.add_argument("--root", action="append", required=True)
    recover = dennis_sub.add_parser("recover", help="Recover an approved inverse under exclusive library control")
    recover.add_argument("inverse")
    recover.add_argument("--root", action="append", required=True)
    recover.add_argument("--plan", required=True, help="Original approved generic plan")
    recover.add_argument("--approve-hash", required=True)
    for command in ("pack", "extract"):
        item = dennis_sub.add_parser(command)
        item.add_argument("input")
        item.add_argument("output")

    register_export_subparser(subparsers)
    register_play_subparser(subparsers)
    register_validate_subparser(subparsers)
    register_mixtape_subparser(subparsers)

    # ---------------- DB commands ----------------
    db_parser = subparsers.add_parser(
        "db",
        help="Database management"
    )

    db_sub = db_parser.add_subparsers(dest="db_cmd", required=True)

    db_set = db_sub.add_parser("set", help="Set active database")
    db_set.add_argument("path")

    db_sub.add_parser("show-active", help="Show active database")
    db_sub.add_parser("clear", help="Clear active database")

    # ---------------- STATUS ----------------
    status = subparsers.add_parser(
        "status",
        help="Show current Pedro database status"
    )
    status.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON"
    )

    # ---------------- SCAN ----------------
    analyze = subparsers.add_parser(
        "analyze",
        aliases=["scan"],
        help="Analyze music library and update database"
    )

    # ---------------- ANALYZE (alias for scan) ----------------

    analyze.add_argument("--src", help="Source music directory")
    analyze.add_argument("--lib", help="Canonical library root")
    analyze.add_argument(
        "--db-mode",
        choices=["full", "schema-only", "db-update-only", "normalize-only"],
        default="full",
        help="Database update mode"
    )
    analyze.add_argument(
        "--with-fingerprint",
        action="store_true",
        help="Enable audio fingerprinting"
    )
    analyze.add_argument(
        "--search-covers",
        action="store_true",
        help="Search for album art"
    )
    analyze.add_argument(
        "--no-overwrite",
        action="store_true",
        help="Do not overwrite existing metadata"
    )

    # ---------------- PREVIEW ----------------
    preview_parser = subparsers.add_parser(
        "preview",
        help="Preview pending filesystem actions (read-only)"
    )
    preview_parser.add_argument("--limit", type=int)

    # ---------------- GENRES ----------------
    register_genres_commands(subparsers)

    # ---------------- DUPLICATES ----------------
    dup_parser = subparsers.add_parser(
        "dupes",
        help="Duplicate cluster analysis"
    )
    dup_sub = dup_parser.add_subparsers(dest="dup_cmd", required=True)

    # ---------------- DUPES SUGGEST ----------------
    suggest = dup_sub.add_parser(
        "suggest",
        help="Suggest primary file for a duplicate cluster",
    )

    suggest.add_argument("cluster_id", type=int)

    suggest.add_argument(
        "--prefer-smallest",
        action="store_true",
        help="Prefer smallest file instead of largest",
    )

    suggest.add_argument(
        "--prefer-lossy",
        action="store_true",
        help="Prefer lossy formats instead of lossless",
    )

    suggest.add_argument(
        "--prefer-container",
        help="Comma-separated container priority (e.g. mp3,ogg,aac)",
    )

    suggest.add_argument(
        "--ignore-detected",
        action="store_true",
        help="Ignore detected container and use extension only",
    )

    dup_sub.add_parser(
        "stats",
        help="Show duplicate cluster statistics"
    )

    largest_parser = dup_sub.add_parser(
        "largest",
        help="Show largest duplicate clusters"
    )
    largest_parser.add_argument("--top", type=int, default=10)

    # ---------------- APPLY ----------------
    apply_parser = subparsers.add_parser(
        "apply",
        help="Apply pending filesystem actions"
    )

    apply_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate execution without modifying files"
    )
    apply_parser.add_argument("--root", action="append", default=[], help="Authorized absolute source or destination root (repeatable)")
    apply_parser.add_argument("--approve-hash", help="Execute the exact plan identified by this preview hash")
    apply_parser.add_argument("--archive-root", help="Explicit authorized archive root")
    apply_parser.add_argument("--quarantine-root", help="Explicit authorized quarantine root")
    apply_parser.add_argument("--delete-authorization", help="Separately authorize permanent deletion for this plan hash")

    apply_parser.add_argument(
        "--limit",
        type=int,
        help="Limit number of actions"
    )
    
    apply_parser.add_argument(
        "--create-trash-root",
        action="store_true",
        help="Allow automatic creation of the override trash directory"
    )
    

    apply_parser.add_argument(
        "--delete-permanent", "--delete-permanently",
        action="store_true",
        help="Permanently delete files instead of quarantining"
    )

    apply_parser.add_argument(
        "--yes-i-know-what-im-doing",
        action="store_true",
        dest="confirm_permanent",
        help="Required to enable permanent deletion"
    )

    apply_parser.add_argument(
        "--trash-root",
        help="Override quarantine directory for this run"
    )

    apply_parser.add_argument(
        "--normalize-art",
        action="store_true",
        help="Normalize album art after move/archive"
    )

    dup_sub.add_parser("doctor", help="Run Pedro diagnostics")


    # ---------------- Parse args ----------------
    recovery = subparsers.add_parser("recover-scan", help="Complete a verified pending scan")
    recovery.add_argument("--confirm", required=True, metavar="SCAN_UUID")
    recovery.add_argument(
        "--ack-rollback",
        action="store_true",
        help="Acknowledge a verified uncommitted scan and permit retry"
    )
    args = parser.parse_args()
    if args.command == "recover-scan":
        from backend.scan_receipt import finish, acknowledge_rollback
        try:
            if args.ack_rollback:
                print(json.dumps(acknowledge_rollback(args.confirm)))
            else:
                print(finish(args.confirm))
            return 0
        except (RuntimeError, ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if args.command == "dennis":
        from backend.dennis_bridge import DennisCLI, DennisError, generic_plan
        from backend.preview_service import build_execution_plan
        import tempfile
        from pathlib import Path
        try:
            cli = DennisCLI()
            if args.dennis_action == "plan":
                db = get_active_db()
                if not db:
                    raise RuntimeError("NO_ACTIVE_DB")
                snapshot = build_execution_plan(db, args.root, archive_root=args.archive_root, quarantine_root=args.quarantine_root)
                result = generic_plan(snapshot)
                with tempfile.TemporaryDirectory(prefix="pedro-dennis-plan-") as tmp:
                    path = Path(tmp) / "plan.json"
                    path.write_text(json.dumps(result), encoding="utf-8")
                    cli.validate(path)
            elif args.dennis_action == "validate":
                result = cli.validate(args.plan)
            elif args.dennis_action == "invert":
                result = cli.invert(args.plan)
            elif args.dennis_action in ("reconcile", "recover"):
                from backend.dennis_reconcile import classify_inverse, recover_inverse
                cli.validate(args.inverse)
                db = get_active_db()
                if not db:
                    raise RuntimeError("NO_ACTIVE_DB")
                inverse = json.loads(Path(args.inverse).read_text(encoding="utf-8"))
                if args.dennis_action == "recover" and cli.invert(args.plan) != inverse:
                    raise RuntimeError("INVERSE_PLAN_MISMATCH")
                result = (recover_inverse(db, args.root, inverse, args.approve_hash)
                          if args.dennis_action == "recover" else classify_inverse(db, args.root, inverse))
            elif args.dennis_action == "pack":
                result = cli.pack(args.input, args.output)
            else:
                result = cli.extract(args.input, args.output)
            print(json.dumps(result, ensure_ascii=False))
            if args.dennis_action == "recover" and any(item["status"] in ("unresolved", "failed", "blocked") for item in result["operations"]):
                return 1
            return 0
        except (DennisError, OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as exc:
            print(json.dumps({"error": getattr(exc, "diagnostic", str(exc))}), file=sys.stderr)
            return 2
    if args.command == "test":
        from cli.test_runner import run_tests
        return run_tests(verbose=args.verbose, only=args.only, fail_fast=args.fail_fast)
    if args.command == "apply":
        from pathlib import Path
        from backend.execute_actions import execute_move_batch, validate_execution_schema, unresolved_execution_records
        from backend.preview_service import build_execution_plan

        try:
            if args.confirm_permanent or args.normalize_art or args.trash_root or args.create_trash_root or args.limit:
                raise RuntimeError("UNSUPPORTED_APPLY_OPTION")
            if args.approve_hash is not None and not args.approve_hash:
                raise RuntimeError("APPROVAL_REQUIRED")
            if args.dry_run and args.approve_hash is not None:
                raise RuntimeError("DRY_RUN_CANNOT_EXECUTE")
            db_path = get_active_db()
            if not db_path or not Path(db_path).is_absolute() or not Path(db_path).is_file():
                raise RuntimeError("ACTIVE_DB_NOT_FOUND")
            with sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True) as conn:
                conn.execute("PRAGMA foreign_keys=ON")
                validate_execution_schema(conn)
                if unresolved_execution_records(conn):
                    raise RuntimeError("UNRESOLVED_EXECUTION_RECORDS")
            preview = build_execution_plan(db_path, args.root, archive_root=args.archive_root, quarantine_root=args.quarantine_root)
            actions = preview["plan"]["actions"]
            if args.approve_hash is None:
                print(json.dumps({"mode": "preview", "plan_hash": preview["plan_hash"], "move_count": sum(a["action"] == "move" for a in actions), "actions": actions, "capacity": preview["capacity"]}, indent=2))
                return 0
            has_permanent = any(a.get("delete_mode") == "permanent" for a in actions)
            if has_permanent and not args.delete_permanent and args.delete_authorization != args.approve_hash:
                raise RuntimeError("PERMANENT_DELETE_AUTHORIZATION_REQUIRED")
            if has_permanent and not args.delete_permanent and sys.stdin.isatty():
                if input("Type DELETE to authorize permanent deletion: ") != "DELETE":
                    raise RuntimeError("PERMANENT_DELETE_CONFIRMATION_REQUIRED")
            result = execute_move_batch(db_path, args.root, args.approve_hash, archive_root=args.archive_root, quarantine_root=args.quarantine_root, permanent_approval=args.approve_hash if args.delete_permanent else args.delete_authorization)
            eligible = [a for a in actions if a.get("delete_mode") == "quarantine" and a["id"] in result["successful"]]
            purge = bool(eligible) and not (result["failed"] or result["unresolved"] or result["unattempted"]) and args.delete_permanent
            if eligible and not purge and not (result["failed"] or result["unresolved"] or result["unattempted"]) and sys.stdin.isatty():
                try:
                    purge = input("Permanently erase all deletion backups? Type DELETE to confirm: ") == "DELETE"
                except EOFError:
                    purge = False
            if purge:
                from backend.dennis_reconcile import purge_backups
                result["backup_purge"] = purge_backups(db_path, args.root, args.approve_hash)
                result["unresolved"].extend(result["backup_purge"]["unresolved"])
            else:
                result["backup_purge"] = {"purged": [], "retained": [a["id"] for a in eligible]}
            result["counts"] = {key: len(result[key]) for key in ("successful", "failed", "unresolved", "unattempted")}
            print(json.dumps(result, indent=2))
            return 1 if result["failed"] or result["unresolved"] or result["unattempted"] else 0
        except (RuntimeError, OSError, sqlite3.Error, ValueError) as error:
            print(json.dumps({"error": getattr(error, "diagnostic", str(error))}), file=sys.stderr)
            return 2
    if args.command == "version":
        print(importlib.metadata.version("pedro-organiza"))
        return
    
    # Generic subcommand handler (for modular CLIs)
    if hasattr(args, "func"):
        return args.func(args)

    # ---------------- DB commands ----------------
    if args.command == "db":
        if args.db_cmd == "set":
            from backend.startup_service import activate_pedro_db

            try:
                result = activate_pedro_db(args.path)
            except (RuntimeError, OSError, sqlite3.Error, ValueError) as exc:
                print(json.dumps({"error": getattr(exc, "diagnostic", str(exc))}), file=sys.stderr)
                return 2

            print(f"{msg('DB_SET')}: {result['active_db_path']}")
            return 0

        if args.db_cmd == "show-active":
            db = get_active_db()
            if db:
                print(f"{msg('DB_ACTIVE')}: {db}")
            else:
                print(msg("NO_ACTIVE_DB"))
            return

        if args.db_cmd == "clear":
            clear_active_db()
            print(msg("DB_CLEARED"))
            return

    # ---------------- STATUS ----------------
    if args.command == "status":
        from backend.db_schema import SCHEMA_VERSION
        db_path = get_active_db()

        result = {
            "active_db": db_path,
            "exists": False,
            "is_pedro_db": False,
            "files": None,
            "genres": None,
            "schema_version": None,
            "code_schema_version": SCHEMA_VERSION,
            "is_compatible": False,
            "schema_outdated": False,
            "schema_ahead": False,
        }

        if not db_path:
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(msg("NO_ACTIVE_DB"))
            return

        result["exists"] = os.path.exists(db_path)

        if not result["exists"]:
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(msg("DB_FILE_NOT_FOUND"))
            return

        try:
            info = inspect_pedro_db(db_path)
        except Exception as e:
            result["error"] = str(e)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(msg("DB_INSPECTION_FAILED"))
            return

        result["is_pedro_db"] = info.get("is_pedro_db", False)

        result["is_compatible"] = info.get("is_compatible", False)
        schema = info.get("schema", {}).get("schema_version")
        result["schema_version"] = schema

        if type(schema) is int:
            result["schema_outdated"] = schema < SCHEMA_VERSION
            result["schema_ahead"] = schema > SCHEMA_VERSION

        if not result["is_compatible"]:
            result["error"] = info.get("error") or "INCOMPATIBLE_SCHEMA"
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(result["error"])
            return 2


        if not result["is_pedro_db"]:
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(msg("NOT_PEDRO_DB"))
            return

        from pathlib import Path

        conn = sqlite3.connect(
            Path(db_path).resolve().as_uri() + "?mode=ro",
            uri=True,
        )
        conn.row_factory = sqlite3.Row
        try:
            result["files"] = conn.execute(
                "SELECT COUNT(*) AS c FROM files"
            ).fetchone()["c"]

            result["genres"] = conn.execute(
                "SELECT COUNT(*) AS c FROM genres"
            ).fetchone()["c"]

        finally:
            conn.close()

        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(msg("PEDRO_DB_OK"))
            print(f"{msg('FILES_COUNT')}: {result['files']}")
            print(f"{msg('GENRES_COUNT')}: {result['genres']}")
            print(f"{msg('SCHEMA_VERSION')}: {result['schema_version']}")

        return
    

    # ---------------- Commands that require DB ----------------
    db_path = get_active_db()

    # Commands that are allowed to bootstrap a new DB
    BOOTSTRAP_COMMANDS = {"analyze", "scan"}

    if not db_path:
        print(msg("MUSIC_DB_NOT_SET"))
        return 2 if args.command == "migrate" else None

    # If DB path exists but file doesn't:
    # Allow analyze to create it, block everything else
    if not os.path.exists(db_path) and args.command not in BOOTSTRAP_COMMANDS:
        print(msg("DB_FILE_NOT_FOUND"))
        return 2 if args.command == "migrate" else None

    from backend.paths import BASE_CONFIG_DIR
    from pathlib import Path
    import datetime

    if args.command in ("doctor", "status") or args.diagnostic_file is not None:
        from pathlib import Path
        from datetime import datetime
        from backend.paths import BASE_CONFIG_DIR
        from backend.diagnostics import write_diagnostic_report

        # Decide output path
        if args.diagnostic_file:
            out_path = args.diagnostic_file
        else:
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            out_path = str(Path(BASE_CONFIG_DIR) / f"diagnostic-{ts}.json")

        # Generate diagnostic
        hash_value = write_diagnostic_report(db_path, out_path)

        print(f"Diagnostic written to: {out_path}")
        print(f"Deterministic hash: {hash_value}")

    if args.command == "doctor":
        from backend.doctor.runner import run_doctor, build_doctor_payload
        from backend.doctor.reporting import write_report

        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            results = run_doctor(conn)

        payload = build_doctor_payload(results)
        report_path = write_report(payload)

        print("Doctor report written to:")
        print(report_path)

        return

    # ---------- GENRES ----------
    if args.command == "genres":
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            handle_genres(args, conn)
        return

    # ---------- DUPLICATES ----------
    elif args.command == "dupes":
        from backend.dupe_service import list_clusters, cluster_stats

        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row

            if args.dup_cmd == "stats":
                stats = cluster_stats(conn)
                print(json.dumps(stats, indent=2))
                return

            if args.dup_cmd == "largest":
                clusters = list_clusters(conn)[:args.top]
                payload = {
                    "top": args.top,
                    "clusters": clusters,
                }
                print(json.dumps(payload, indent=2))
                return

            if args.dup_cmd == "suggest":
                from backend.dupe_service import suggest_primary
                from backend.dupe_service import find_cluster_by_member, get_cluster

                containers = []
                if args.prefer_container:
                    containers = [
                        c.strip().lower()
                        for c in args.prefer_container.split(",")
                        if c.strip()
                    ]

                cluster_id = args.cluster_id

                # fallback: treat input as file_id
                if not get_cluster(conn, cluster_id):
                    resolved = find_cluster_by_member(conn, cluster_id)
                    if resolved:
                        cluster_id = resolved

                result = suggest_primary(
                    conn,
                    cluster_id,
                    prefer_lossless=not args.prefer_lossy,
                    prefer_largest=not args.prefer_smallest,
                    prefer_containers=containers,
                    ignore_detected=args.ignore_detected,
                )

                print(json.dumps(result, indent=2))
                return

        print("Unknown dup subcommand")
        return
        

    # ---------- ANALYZE ----------
    elif args.command == "analyze":
        from backend.consolidate_music import analyze_files

        analyze_files(
            src=args.src,
            lib=args.lib,
            db_path=db_path,
            progress=True,
            with_fingerprint=args.with_fingerprint,
            search_covers=args.search_covers,
            db_mode=args.db_mode,
            no_overwrite=args.no_overwrite,
        )
        return

    # ---------- PREVIEW ----------
    elif args.command == "preview":
        from backend.preview_service import preview_apply

        result = preview_apply(limit=getattr(args, "limit", None))
        print(json.dumps(result, indent=2))
        return

    # ---------- APPLY ----------
    elif args.command == "apply":

        from backend.apply_service import apply_actions

        try:
            summary = apply_actions(
                dry_run=args.dry_run,
                permanent_delete=args.delete_permanent,
                confirm_permanent=args.confirm_permanent,
                limit=args.limit,
                normalize_art=args.normalize_art,
                trash_root=args.trash_root,
                allow_create_trash=args.create_trash_root,
            )

            print(json.dumps(summary, indent=2))

        except RuntimeError as e:
            print(str(e))

        return
    
    elif args.command == "migrate":
        from backend.db_migrations import run_migrations

        try:
            if args.upgrade_v8 or args.upgrade_v9:
                from backend.db_migrations import upgrade_catalog
                source_version = 8 if args.upgrade_v8 else 9
                print(f"Schema upgraded: version {upgrade_catalog(db_path, from_version=source_version)}")
                return 0
            conn = sqlite3.connect(
                Path(db_path).resolve().as_uri() + "?mode=ro",
                uri=True,
            )
            try:
                final = run_migrations(conn, verbose=False)
            finally:
                conn.close()

            print(f"Schema validated: version {final}")
            return 0

        except (RuntimeError, OSError, sqlite3.Error, ValueError) as exc:
            print(json.dumps({"error": getattr(exc, "diagnostic", str(exc))}), file=sys.stderr)
            return 2


if __name__ == "__main__":
    sys.exit(main())

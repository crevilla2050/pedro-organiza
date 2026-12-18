import argparse
import json
import sys
from pathlib import Path

from backend.export_preview import build_preview, build_export_execution_plan


def cmd_export_preview(args):
    preset_path = Path(args.preset)

    if not preset_path.exists():
        print(f"Preset not found: {preset_path}")
        return 1

    if args.root:
        try:
            preview = build_export_execution_plan(args.db, str(preset_path), args.root)
        except (RuntimeError, ValueError, OSError) as error:
            print(json.dumps({"error": getattr(error, "diagnostic", str(error))}), file=sys.stderr)
            return 2
        print(json.dumps(preview, indent=2))
        return 0
    preview = build_preview(args.db, str(preset_path))

    # ---------- JSON output ----------
    if args.json:
        print(json.dumps(preview, indent=2))
        return 0

    # ---------- Human summary ----------
    summary = preview["summary"]

    print("\n📦 Export Preview")
    print("────────────────────────────")
    print(f"Preset:        {summary.get('preset_name')}")
    print(f"Target root:   {summary.get('target_root')}")
    print(f"Files:         {summary.get('total_files')}")
    print(f"Total size:    {summary.get('total_size_bytes'):,} bytes")
    print(f"Conflicts:     {summary.get('conflict_count')}")
    print(f"Preview hash:  {preview.get('preview_hash')}")
    print()

    # Optional list preview
    if args.limit > 0:
        print("Sample files:")
        for item in preview["items"][: args.limit]:
            print(f"  {item['destination']}")

    return 0


def cmd_export_apply(args):
    from backend.execute_actions import execute_move_batch
    import sqlite3
    try:
        result = execute_move_batch(args.db, args.root, args.approve_hash, export_preset=args.preset)
        result["counts"] = {key: len(result[key]) for key in ("successful", "failed", "unresolved", "unattempted")}
        print(json.dumps(result, indent=2))
        return 1 if result["failed"] or result["unresolved"] or result["unattempted"] else 0
    except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
        print(json.dumps({"error": getattr(error, "diagnostic", str(error))}), file=sys.stderr)
        return 2


def register_export_subparser(subparsers):
    export_parser = subparsers.add_parser(
        "export",
        help="Export operations"
    )

    export_sub = export_parser.add_subparsers(dest="export_cmd")

    # ---------- preview ----------
    preview_parser = export_sub.add_parser(
        "preview",
        help="Preview export preset deterministically"
    )

    preview_parser.add_argument(
        "preset",
        help="Path to preset JSON"
    )

    preview_parser.add_argument(
        "--db",
        required=True,
        help="SQLite database path"
    )

    preview_parser.add_argument(
        "--json",
        action="store_true",
        help="Output full JSON preview"
    )

    preview_parser.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Show first N files (default 5)"
    )
    preview_parser.add_argument("--root", action="append", default=[], help="Authorized absolute root (repeatable)")

    preview_parser.set_defaults(func=cmd_export_preview)

    apply_parser = export_sub.add_parser("apply", help="Execute an approved COPY export")
    apply_parser.add_argument("preset")
    apply_parser.add_argument("--db", required=True)
    apply_parser.add_argument("--root", action="append", required=True)
    apply_parser.add_argument("--approve-hash", required=True)
    apply_parser.set_defaults(func=cmd_export_apply)

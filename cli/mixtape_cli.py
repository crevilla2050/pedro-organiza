"""Free CLI for persistent Mixtapes and their JSON interchange."""

import json
import sqlite3
import sys
from pathlib import Path

from backend.db_state import get_active_db
from backend.playlists import mixtape
from backend.playlists.selection import parse_ids


def register_mixtape_subparser(subparsers):
    parser = subparsers.add_parser("mixtape", help="Manage catalog-bound Mixtapes")
    commands = parser.add_subparsers(dest="mixtape_command", required=True)
    create = commands.add_parser("create")
    create.add_argument("name")
    create.add_argument("--description")
    commands.add_parser("list")
    show = commands.add_parser("show")
    show.add_argument("name")
    for command in ("rename", "duplicate"):
        item = commands.add_parser(command)
        item.add_argument("name")
        item.add_argument("new_name")
    add = commands.add_parser("add")
    add.add_argument("name")
    add.add_argument("--database-id", required=True)
    add.add_argument("--ids", required=True, help="Ordered file IDs and ranges, e.g. 4,7,4")
    remove = commands.add_parser("remove")
    remove.add_argument("name")
    remove.add_argument("--entry", type=int, required=True)
    reorder = commands.add_parser("reorder")
    reorder.add_argument("name")
    reorder.add_argument("--entry", type=int, required=True)
    reorder.add_argument("--to-position", type=int, required=True)
    delete = commands.add_parser("delete")
    delete.add_argument("name")
    export = commands.add_parser("export")
    export.add_argument("name")
    export.add_argument("--output", help="Create a new JSON file instead of writing to stdout")
    imp = commands.add_parser("import")
    imp.add_argument("file")
    imp.add_argument("--name", help="Override the imported Mixtape name")
    validate = commands.add_parser("validate", help="Validate JSON structure without resolving references")
    validate.add_argument("file")
    parser.set_defaults(func=handle_mixtape)


def handle_mixtape(args):
    try:
        command = args.mixtape_command
        data = mixtape.load_manifest(args.file) if command in ("import", "validate") else None
        if command == "validate":
            result = {"schema": mixtape.SCHEMA, "valid": True, "entries": len(data["entries"])}
        else:
            write = command not in ("list", "show", "export")
            with mixtape.catalog(get_active_db(), write=write) as conn:
                if command == "create": result = mixtape.create(conn, args.name, args.description)
                elif command == "list": result = mixtape.list_mixtapes(conn)
                elif command == "show": result = mixtape.show(conn, args.name)
                elif command == "rename": result = mixtape.rename(conn, args.name, args.new_name)
                elif command == "duplicate": result = mixtape.duplicate(conn, args.name, args.new_name)
                elif command == "add": result = mixtape.add(conn, args.name, args.database_id, parse_ids(args.ids))
                elif command == "remove": result = mixtape.remove(conn, args.name, args.entry)
                elif command == "reorder": result = mixtape.reorder(conn, args.name, args.entry, args.to_position)
                elif command == "delete": result = mixtape.delete(conn, args.name)
                elif command == "export": result = mixtape.export_manifest(conn, args.name)
                elif command == "import": result = mixtape.import_manifest(conn, data, args.name)
                else: raise ValueError("Unsupported Mixtape command")
        payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        if command == "export" and args.output:
            with Path(args.output).expanduser().open("x", encoding="utf-8") as stream:
                stream.write(payload)
        else:
            sys.stdout.write(payload)
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        print(f"Mixtape error: {error}", file=sys.stderr)
        return 2

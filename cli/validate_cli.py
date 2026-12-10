import json
import sys

from pathlib import Path

from backend.playlists.contract import (
    load_playlist,
    transcode_roots,
)


def register_validate_subparser(subparsers):
    parser = subparsers.add_parser(
        "validate",
        help="Validate Pedro JSON artifacts",
    )

    parser.add_argument(
        "filename",
        help="JSON artifact to validate",
    )

    parser.add_argument(
        "--fix-paths",
        nargs=2,
        action="append",
        metavar=("OLD_ROOT", "NEW_ROOT"),
        help="Replace a playlist root (repeatable)",
    )

    parser.add_argument(
        "--output",
        help="Write transformed JSON to a new file",
    )

    parser.set_defaults(func=handle_validate)


def handle_validate(args):
    try:
        if args.output and not args.fix_paths:
            raise ValueError(
                "--output requires --fix-paths"
            )

        playlist = load_playlist(args.filename)

        print(f"Schema: {playlist['schema']}")
        print(f"Tracks: {len(playlist['tracks'])}")
        print("Structural validation: PASSED")

        roots = sorted({
            track["root"]
            for track in playlist["tracks"]
            if "root" in track
        })

        if roots:
            print("\nDeclared roots:")

            for root in roots:
                print(f"  {root}")

        if args.fix_paths:
            result, changed = transcode_roots(
                playlist,
                args.fix_paths,
            )

            print("\nRoot transcoding:")

            for old_root, new_root in args.fix_paths:
                print(f"  {old_root} -> {new_root}")

                if old_root not in roots:
                    print("    WARNING: Root not found")

            print(f"Tracks transformed: {changed}")

            if args.output:
                destination = Path(args.output).expanduser()

                payload = json.dumps(
                    result,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                ) + "\n"

                with destination.open(
                    "x",
                    encoding="utf-8",
                ) as stream:
                    stream.write(payload)

                print(f"Output: {destination}")
            else:
                print("\nPreview only. No output written.")

        print("\nOriginal JSON remains unchanged.")
        print("Track availability has not been verified.")

        return 0

    except (OSError, ValueError, RuntimeError) as error:
        print(
            f"Validation error: {error}",
            file=sys.stderr,
        )
        return 2

"""Local command-line entry point for manual memory exchange."""

import argparse
import sqlite3
import sys
from pathlib import Path

from .storage import SQLiteStorage


class _ExplicitValue(argparse.Action):
    """Reject ambiguous selections instead of silently using the last value."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise argparse.ArgumentError(self, "may only be specified once")
        setattr(namespace, self.dest, values)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m menso.exchange",
        description="Exchange MenSo memories manually using local files.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    migration_help = "Prepare memory UUIDs for all projects in an existing database."
    migrate = commands.add_parser(
        "migrate", help=migration_help, description=migration_help, allow_abbrev=False,
    )
    export = commands.add_parser(
        "export", help="Export one project to a new private JSON file.", allow_abbrev=False,
    )
    load = commands.add_parser(
        "import", help="Import JSON into an existing UUID-migrated database.", allow_abbrev=False,
    )
    for command in (migrate, export, load):
        command.add_argument(
            "--database", required=True, action=_ExplicitValue, type=Path, help="Existing MenSo SQLite database",
        )
    for command in (export, load):
        command.add_argument("--project", required=True, action=_ExplicitValue, help="Exact MenSo project key")
    export.add_argument(
        "--output", required=True, action=_ExplicitValue, type=Path, help="New local JSON file (not overwritten)",
    )
    load.add_argument(
        "--input", required=True, action=_ExplicitValue, type=Path, help="Local MenSo v1 JSON file",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        storage = SQLiteStorage(args.database)
        if args.command == "migrate":
            storage.migrate_observation_uuids()
            message = "UUID migration complete."
        elif args.command == "export":
            storage.export_project_memories(args.project, args.output)
            message = "Export complete."
        else:
            counts = storage.import_project_memories(args.input, args.project)
            message = f"Inserted: {counts['inserted']}; skipped: {counts['skipped']}"
    except KeyboardInterrupt:
        print("MenSo exchange: Interrupted.", file=sys.stderr)
        return 130
    except FileExistsError:
        diagnostic = "Export destination already exists."
    except FileNotFoundError:
        diagnostic = "A required database, file, or directory does not exist."
    except UnicodeError:
        diagnostic = "Could not encode or decode exchange data."
    except ValueError as exc:
        # Storage reports input validation and conflicts without embedding memory text.
        diagnostic = str(exc)
    except sqlite3.Error:
        # SQLite errors can contain arbitrary trigger or schema text.
        diagnostic = f"{args.command.capitalize()} could not complete the database operation."
    except OSError:
        diagnostic = "Could not access a local file or directory for exchange."
    except Exception:
        diagnostic = "Could not complete the exchange operation."
    else:
        print(message)
        return 0
    print(f"MenSo exchange: {diagnostic}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

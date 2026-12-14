"""Verify and publish a private local backup of a MenSo SQLite database."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile


class BackupError(Exception):
    """A safe diagnostic that does not contain database values."""


def create_backup(source: Path, destination: Path) -> str:
    source = source.absolute()
    destination = destination.absolute()
    stage = "validate destination directory"
    try:
        if destination.parent.resolve(strict=True) != destination.parent:
            raise BackupError("use a canonical destination directory without symbolic links")
        # lstat also detects a dangling symlink. The link at publication checks
        # again atomically, so a competing writer cannot be overwritten.
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        else:
            raise BackupError("destination already exists")

        stage = "open source read-only"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live:
            stage = "create private temporary backup"
            with tempfile.TemporaryDirectory(prefix=".menso-backup-", dir=destination.parent) as scratch:
                temporary = Path(scratch) / "backup.sqlite3"
                os.close(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                os.chmod(temporary, 0o600)
                stage = "copy source using SQLite backup"
                with closing(sqlite3.connect(temporary)) as copy:
                    live.backup(copy)
                    # Publish a standalone file, not a file that depends on a WAL sidecar.
                    if copy.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                        raise BackupError("could not make the backup standalone")

                stage = "verify backup integrity"
                with closing(sqlite3.connect(temporary.as_uri() + "?mode=ro", uri=True)) as verified:
                    if verified.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise BackupError("backup integrity check failed")

                stage = "calculate backup SHA-256"
                with temporary.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()

                stage = "publish verified backup"
                try:
                    os.link(temporary, destination)
                except FileExistsError:
                    raise BackupError("destination already exists") from None
                stage = "close and clean up backup workspace"
        return digest
    except (OSError, RuntimeError, sqlite3.Error) as error:
        # SQLite errors can mention schema or values. Do not echo them.
        raise BackupError(f"could not {stage} ({type(error).__name__})") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, action="append", required=True, help="Existing SQLite database")
    parser.add_argument("--destination", type=Path, action="append", required=True,
                        help="New backup file in a private directory")
    args = parser.parse_args()
    for option in ("source", "destination"):
        if len(getattr(args, option)) != 1:
            parser.error(f"--{option} must be specified exactly once")
    source, destination = args.source[0], args.destination[0]
    try:
        digest = create_backup(source, destination)
    except BackupError as error:
        print(f"MenSo backup: {error}.", file=sys.stderr)
        return 1
    print(json.dumps({"path": str(destination.absolute()), "sha256": digest}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

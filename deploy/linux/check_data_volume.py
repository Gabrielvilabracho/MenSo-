"""Fail closed unless the pilot database belongs to the expected Linux mount."""

import argparse
import json
from pathlib import Path
import subprocess
import sys


def check_volume(mount: Path, database: Path, expected_uuid: str) -> None:
    if not mount.is_absolute() or mount == Path("/") or not mount.is_dir():
        raise ValueError(f"{mount}: expected an existing absolute data mount other than /.")
    if mount.resolve(strict=True) != mount:
        raise ValueError(f"{mount}: use the canonical data mount path, without symbolic links.")
    if not expected_uuid or expected_uuid != expected_uuid.strip():
        raise ValueError("A filesystem UUID must be configured.")
    if database.parent != mount or database.resolve() != database:
        raise ValueError(f"{database}: database must resolve to a direct child of {mount}, without symbolic links.")
    if database.exists() and not database.is_file():
        raise ValueError(f"{database}: expected a regular database file.")

    # Query the visible mount, not fstab. For an existing DB, this also detects
    # a file mounted over the DB itself. Otherwise query its existing parent.
    target = database if database.exists() else mount
    try:
        result = subprocess.run(
            ["/usr/bin/findmnt", "--kernel", "--list", "--json", "--output", "TARGET,UUID",
             "--target", str(target)],
            check=True, capture_output=True, text=True, timeout=5,
        )
        entries = json.loads(result.stdout)["filesystems"]
        if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
            raise ValueError("Expected one visible mount.")
        entry = entries[0]
        if not isinstance(entry.get("target"), str):
            raise ValueError("Missing mount target.")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        raise ValueError(f"{target}: cannot verify the live mount with findmnt.") from None

    if entry["target"] != str(mount):
        raise ValueError(f"{mount}: not the exact mount point for {database} (found {entry['target']}).")
    if not isinstance(entry.get("uuid"), str) or not entry["uuid"].strip():
        raise ValueError(f"{mount}: cannot verify the filesystem UUID.")
    if entry["uuid"] != expected_uuid:
        raise ValueError(f"{mount}: filesystem UUID mismatch (expected {expected_uuid}, found {entry['uuid']}).")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", type=Path, required=True, help="Exact data mount point")
    parser.add_argument("--uuid", required=True, help="Expected filesystem UUID")
    parser.add_argument("--database", type=Path, required=True, help="Database path directly under the mount")
    args = parser.parse_args()
    try:
        check_volume(args.mount, args.database, args.uuid)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"MenSo volume check: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

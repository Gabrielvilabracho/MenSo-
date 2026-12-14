"""Verify the data volume, create one local backup, and upload it once."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid


_COMMANDS = Path(__file__).resolve().parent


class JobError(Exception):
    """A safe backup job diagnostic."""


def _run(script: str, stage: str, *args: str, read_result: bool = False) -> str:
    try:
        result = subprocess.run(
            [sys.executable, "-B", str(_COMMANDS / script), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if read_result else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (OSError, UnicodeError):
        raise JobError(f"{stage} failed: could not run command or read its result") from None
    if result.returncode:
        raise JobError(f"{stage} failed (exit {result.returncode})")
    return result.stdout if read_result else ""


def _backup_digest(report: str, copy: Path) -> str:
    try:
        payload = json.loads(report)
        digest = payload["sha256"]
        if payload["path"] == str(copy) and isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
            return digest
    except (ValueError, KeyError, TypeError):
        pass
    raise JobError("invalid local backup result")


def run_job(mount: Path, expected_uuid: str, database: Path, bucket: str, prefix: str) -> dict[str, str]:
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
        raise JobError("configure a valid backup bucket name")
    if not re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*", prefix):
        raise JobError("configure a backup prefix without leading or trailing slashes")
    mount, database = mount.absolute(), database.absolute()
    spool = mount / ".menso-backups"
    # Keep the mounted directory open for the entire job to prevent a normal
    # unmount between preflight and staging.
    mount_fd = os.open(mount, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _run("check_data_volume.py", "verify data volume",
             "--mount", str(mount), "--uuid", expected_uuid, "--database", str(database))
        pinned = os.fstat(mount_fd)
        if not os.path.samestat(pinned, mount.stat()):
            raise JobError("data mount changed during verification")

        spool_info = spool.lstat()
        if (not stat.S_ISDIR(spool_info.st_mode) or stat.S_IMODE(spool_info.st_mode) != 0o700
                or spool_info.st_uid != os.geteuid() or spool_info.st_dev != pinned.st_dev):
            raise JobError("backup directory must be a private 0700 directory on the data volume")

        with tempfile.TemporaryDirectory(prefix="run-", dir=spool) as scratch:
            copy = Path(scratch) / "backup.sqlite3"
            report = _run("backup_sqlite.py", "create local backup",
                          "--source", str(database), "--destination", str(copy), read_result=True)
            digest = _backup_digest(report, copy)
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            key = f"{prefix}/{timestamp}-{uuid.uuid4().hex}.sqlite3"
            _run("upload_backup.py", "upload backup",
                 "--source", str(copy), "--sha256", digest, "--bucket", bucket, "--key", key)
        return {"bucket": bucket, "key": key, "sha256": digest}
    finally:
        os.close(mount_fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--mount", type=Path, action="append", required=True, help="Exact data mount")
    parser.add_argument("--uuid", action="append", required=True, help="Expected filesystem UUID")
    parser.add_argument("--database", type=Path, action="append", required=True, help="SQLite database on the mount")
    parser.add_argument("--bucket", action="append", required=True, help="Private S3 backup bucket")
    parser.add_argument("--prefix", action="append", required=True, help="Configured backup key prefix")
    args = parser.parse_args()
    for option, values in vars(args).items():
        if len(values) != 1:
            parser.error(f"--{option} must be specified exactly once")
    try:
        receipt = run_job(args.mount[0], args.uuid[0], args.database[0], args.bucket[0], args.prefix[0])
    except (JobError, OSError) as error:
        reason = str(error) if isinstance(error, JobError) else "could not access or clean up the local backup workspace"
        print(f"MenSo backup job: {reason}.", file=sys.stderr)
        return 1
    print(json.dumps(receipt))
    return 0


if __name__ == "__main__":
    sys.exit(main())

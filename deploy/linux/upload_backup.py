"""Verify a local MenSo backup and upload it with one conditional S3 PutObject."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile


_REGION = "eu-west-1"


class UploadError(Exception):
    """A safe diagnostic that does not contain file or client output."""


def upload_backup(source: Path, expected: str, bucket: str, key: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        raise UploadError("expected SHA-256 must contain exactly 64 hexadecimal characters")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) or not key or "\0" in key:
        raise UploadError("provide a valid bucket name and a non-empty object key")

    source = source.absolute()
    try:
        with tempfile.TemporaryDirectory(prefix=".menso-upload-", dir=source.parent) as scratch:
            body = Path(scratch) / "backup.sqlite3"
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as original:
                if not stat.S_ISREG(os.fstat(original.fileno()).st_mode):
                    raise UploadError("source must be a regular backup file")
                with body.open("xb") as staged:
                    os.fchmod(staged.fileno(), 0o600)
                    shutil.copyfileobj(original, staged)

            # Use exactly the verified bytes, even if the original path is replaced later.
            with body.open("rb") as staged:
                digest = hashlib.file_digest(staged, "sha256").digest()
            if digest != bytes.fromhex(expected):
                raise UploadError("SHA-256 mismatch; upload not attempted")

            checksum = base64.b64encode(digest).decode("ascii")
            # Discard ambient profiles, static credentials, proxies and endpoint overrides.
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "AWS_CONFIG_FILE": os.devnull,
                "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
                "AWS_RETRY_MODE": "standard",
                "AWS_MAX_ATTEMPTS": "1",
            }
            try:
                result = subprocess.run(
                    [
                        "aws", "s3api", "put-object",
                        f"--region={_REGION}", f"--endpoint-url=https://s3.{_REGION}.amazonaws.com",
                        f"--bucket={bucket}", f"--key={key}", f"--body={body}",
                        "--if-none-match=*", "--checksum-algorithm=SHA256", f"--checksum-sha256={checksum}",
                        "--no-cli-pager", "--no-cli-auto-prompt",
                    ],
                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except OSError:
                raise UploadError("could not run AWS CLI v2") from None
            if result.returncode:
                raise UploadError(f"PutObject failed (AWS CLI exit {result.returncode}); upload not confirmed")
    except OSError:
        raise UploadError("could not read or stage the local backup, or remove temporary files") from None
    return digest.hex()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source", type=Path, action="append", required=True, help="Local verified backup file")
    parser.add_argument("--sha256", action="append", required=True, help="Expected SHA-256 in hexadecimal")
    parser.add_argument("--bucket", action="append", required=True, help="Pilot backup bucket name")
    parser.add_argument("--key", action="append", required=True, help="New object key under the backup prefix")
    args = parser.parse_args()
    for option, values in vars(args).items():
        if len(values) != 1:
            parser.error(f"--{option} must be specified exactly once")
    try:
        digest = upload_backup(args.source[0], args.sha256[0], args.bucket[0], args.key[0])
    except UploadError as error:
        print(f"MenSo backup upload: {error}.", file=sys.stderr)
        return 1
    print(json.dumps({"bucket": args.bucket[0], "key": args.key[0], "sha256": digest}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

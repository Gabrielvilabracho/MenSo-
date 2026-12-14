import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


_COMMAND = Path(__file__).resolve().parents[1] / "deploy/linux/upload_backup.py"
_PAYLOAD = b"synthetic backup fixture with private data"
_DIGEST = hashlib.sha256(_PAYLOAD).hexdigest()
_BUCKET = "menso-backup-fixture"
_KEY = "pilot/daily/synthetic-copy.sqlite3"


class PilotBackupUploadTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.source = self.root / "backup ?#.sqlite3"
        self.source.write_bytes(_PAYLOAD)
        self.before = (self.source.stat().st_ino, self.source.read_bytes())

    def invoke(self, fake, *, digest=_DIGEST):
        args = [str(_COMMAND), "--source", str(self.source), "--sha256", digest,
                "--bucket", _BUCKET, "--key", _KEY]
        main = runpy.run_path(str(_COMMAND))["main"]
        with (patch.object(sys, "argv", args),
              patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "ambient-fixture",
                                      "AWS_PROFILE": "ambient-fixture",
                                      "AWS_ENDPOINT_URL": "ambient-fixture",
                                      "HTTPS_PROXY": "ambient-fixture"}),
              patch.object(subprocess, "run", side_effect=fake) as client,
              redirect_stdout(io.StringIO()) as stdout,
              redirect_stderr(io.StringIO()) as stderr):
            code = main()
        self.assertEqual((self.source.stat().st_ino, self.source.read_bytes()), self.before)
        self.assertEqual(list(self.root.iterdir()), [self.source])
        return code, stdout.getvalue(), stderr.getvalue(), client.call_count

    def check_request(self, args, **kwargs):
        self.assertEqual(args[:3], ["aws", "s3api", "put-object"])
        flags = dict(s.split("=", 1) for s in args[3:] if "=" in s)
        payload = Path(flags.pop("--body"))
        self.assertEqual(payload.read_bytes(), _PAYLOAD)
        self.assertEqual(stat.S_IMODE(payload.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(payload.parent.stat().st_mode), 0o700)
        self.assertEqual(payload.parent.parent, self.root)
        self.assertNotEqual(payload.stat().st_ino, self.source.stat().st_ino)
        self.assertEqual(flags, {
            "--region": "eu-west-1", "--endpoint-url": "https://s3.eu-west-1.amazonaws.com",
            "--bucket": _BUCKET, "--key": _KEY, "--if-none-match": "*",
            "--checksum-algorithm": "SHA256",
            "--checksum-sha256": base64.b64encode(bytes.fromhex(_DIGEST)).decode("ascii"),
        })
        self.assertCountEqual([flag for flag in args[3:] if "=" not in flag],
                              ["--no-cli-pager", "--no-cli-auto-prompt"])
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["AWS_MAX_ATTEMPTS"], "1")
        for variable in ("AWS_ACCESS_KEY_ID", "AWS_PROFILE", "AWS_ENDPOINT_URL", "HTTPS_PROXY"):
            self.assertNotIn(variable, kwargs["env"])
        for variable in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
            self.assertEqual(kwargs["env"][variable], os.devnull)

    def test_single_conditional_put_prints_safe_success(self):
        def fake(args, **kwargs):
            self.check_request(args, **kwargs)
            return subprocess.CompletedProcess(args, 0)

        code, stdout, stderr, calls = self.invoke(fake)
        self.assertEqual((code, stderr, calls), (0, "", 1))
        self.assertEqual(json.loads(stdout), {"bucket": _BUCKET, "key": _KEY, "sha256": _DIGEST})

    def test_wrong_digest_rejects_before_running_any_client(self):
        code, stdout, stderr, calls = self.invoke(AssertionError("unexpected client"), digest="0" * 64)
        self.assertEqual((code, stdout, calls), (1, "", 0))
        self.assertIn("SHA-256 mismatch", stderr)

    def test_duplicate_key_rejected_before_client(self):
        main = runpy.run_path(str(_COMMAND))["main"]
        args = [
            str(_COMMAND), "--source", str(self.source), "--sha256", _DIGEST,
            "--bucket", _BUCKET, "--key", _KEY, "--key", "pilot/daily/other.sqlite3",
        ]
        with (patch.object(sys, "argv", args),
              patch.object(subprocess, "run") as client,
              redirect_stdout(io.StringIO()) as stdout,
              redirect_stderr(io.StringIO()) as stderr,
              self.assertRaises(SystemExit) as exc):
            main()
        self.assertEqual(exc.exception.code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue().splitlines()[-1],
                         "upload_backup.py: error: --key must be specified exactly once")
        client.assert_not_called()
        self.assertEqual((self.source.stat().st_ino, self.source.read_bytes()), self.before)
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_remote_rejection_does_not_retry_or_print_success(self):
        def fake(args, **kwargs):
            self.check_request(args, **kwargs)
            return subprocess.CompletedProcess(args, 254, stderr=b"PreconditionFailed ambient-fixture")

        code, stdout, stderr, calls = self.invoke(fake)
        self.assertEqual((code, stdout, calls), (1, "", 1))
        self.assertIn("PutObject failed", stderr)
        self.assertNotIn("ambient-fixture", stderr)

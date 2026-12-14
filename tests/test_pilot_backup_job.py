from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import runpy
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID


_DEPLOY = Path(__file__).resolve().parents[1] / "deploy/linux"
_JOB = _DEPLOY / "backup_job.py"
_UUID = "12345678-4321-4321-4321-123456789abc"
_DIGEST = "a1" * 32
_RUN_ID = UUID("12345678-aaaa-4444-bbbb-123456789abc")
_BUCKET = "menso-backup-fixture"
_PREFIX = "pilot/daily"


class PilotBackupJobTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.mount = self.root / "volume"
        self.mount.mkdir()
        self.spool = self.mount / ".menso-backups"
        self.spool.mkdir(mode=0o700)
        self.source = self.mount / "memory.sqlite3"
        self.source.write_bytes(b"synthetic source")
        self.unrelated = self.spool / "unrelated.sqlite3"
        self.unrelated.write_bytes(b"existing file to preserve")

    def invoke(self, *, reject=None, invalid_report=False):
        main = runpy.run_path(str(_JOB))["main"]
        argv = [str(_JOB), "--mount", str(self.mount), "--uuid", _UUID,
                "--database", str(self.source), "--bucket", _BUCKET, "--prefix", _PREFIX]
        seen = []
        key = None

        def fake(command, **kwargs):
            nonlocal key
            self.assertEqual(command[:2], [sys.executable, "-B"])
            name = Path(command[2]).name
            seen.append(name)
            opts = dict(zip(command[3::2], command[4::2], strict=True))
            if name == "check_data_volume.py":
                self.assertEqual(opts, {"--mount": str(self.mount), "--uuid": _UUID, "--database": str(self.source)})
                self.assertEqual(list(self.spool.iterdir()), [self.unrelated])
                return subprocess.CompletedProcess(command, 1 if reject == "mount" else 0, stdout="")
            if name == "backup_sqlite.py":
                self.assertEqual(opts["--source"], str(self.source))
                copy = Path(opts["--destination"])
                self.assertEqual(copy.parent.parent, self.spool)
                self.assertEqual(stat.S_IMODE(copy.parent.stat().st_mode), 0o700)
                copy.write_bytes(b"synthetic staged copy or partial file")
                report = {"path": str(self.source if invalid_report else copy), "sha256": _DIGEST}
                return subprocess.CompletedProcess(command, 1 if reject == "copy" else 0, stdout=json.dumps(report))
            self.assertEqual(name, "upload_backup.py")
            copy = Path(opts["--source"])
            self.assertEqual(copy.parent.parent, self.spool)
            self.assertTrue(copy.is_file())
            self.assertEqual(opts["--sha256"], _DIGEST)
            self.assertEqual(opts["--bucket"], _BUCKET)
            key = opts["--key"]
            pattern = rf"{_PREFIX}/[0-9]{{8}}T[0-9]{{6}}Z-{_RUN_ID.hex}\.sqlite3"
            self.assertIsNotNone(re.fullmatch(pattern, key))
            return subprocess.CompletedProcess(command, 1 if reject == "upload" else 0, stdout="")

        with (patch.object(sys, "argv", argv), patch("uuid.uuid4", return_value=_RUN_ID),
              patch.object(subprocess, "run", side_effect=fake),
              redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr):
            status = main()
        self.assertEqual(list(self.spool.iterdir()), [self.unrelated])
        self.assertEqual(self.unrelated.read_bytes(), b"existing file to preserve")
        self.assertEqual(self.source.read_bytes(), b"synthetic source")
        return status, seen, key, stdout.getvalue(), stderr.getvalue()

    def test_success_forwards_digest_and_cleans_up_only_this_run(self):
        result, calls, key, stdout, stderr = self.invoke()
        self.assertEqual(calls, ["check_data_volume.py", "backup_sqlite.py", "upload_backup.py"])
        self.assertEqual((result, stderr), (0, ""))
        self.assertEqual(json.loads(stdout), {"bucket": _BUCKET, "key": key, "sha256": _DIGEST})

    def test_invalid_mount_does_not_create_or_upload(self):
        result, calls, _, stdout, stderr = self.invoke(reject="mount")
        self.assertEqual((result, calls, stdout), (1, ["check_data_volume.py"], ""))
        self.assertIn("verify data volume failed", stderr)

    def test_rejects_nonprivate_or_symlink_staging_root_before_backup(self):
        for kind in ("permissive", "symlink"):
            with self.subTest(kind=kind):
                if kind == "permissive":
                    self.spool.chmod(0o750)
                else:
                    actual = self.spool.with_name("previous-spool")
                    self.spool.rename(actual)
                    self.spool.symlink_to(actual, target_is_directory=True)
                try:
                    status, calls, key, stdout, stderr = self.invoke()
                    self.assertEqual((status, calls, key, stdout), (1, ["check_data_volume.py"], None, ""))
                    self.assertEqual(
                        stderr, "MenSo backup job: backup directory must be a private "
                                "0700 directory on the data volume.\n",
                    )
                finally:
                    if kind == "permissive":
                        self.spool.chmod(0o700)
                    else:
                        self.spool.unlink()
                        actual.rename(self.spool)

    def test_copy_failure_cleans_up_and_does_not_upload(self):
        result, calls, _, stdout, stderr = self.invoke(reject="copy")
        self.assertEqual((result, calls, stdout), (1, ["check_data_volume.py", "backup_sqlite.py"], ""))
        self.assertIn("create local backup failed", stderr)

    def test_unexpected_report_path_never_uploads_source(self):
        result, calls, _, stdout, stderr = self.invoke(invalid_report=True)
        self.assertEqual((result, calls, stdout), (1, ["check_data_volume.py", "backup_sqlite.py"], ""))
        self.assertIn("invalid local backup result", stderr)

    def test_upload_rejection_is_reported_without_retry_and_cleans_up(self):
        result, calls, _, stdout, stderr = self.invoke(reject="upload")
        self.assertEqual((result, stdout), (1, ""))
        self.assertEqual(calls, ["check_data_volume.py", "backup_sqlite.py", "upload_backup.py"])
        self.assertIn("upload backup failed", stderr)

    def test_units_run_unprivileged_on_the_expected_mount_every_four_hours(self):
        service = (_DEPLOY / "menso-backup.service").read_text().splitlines()
        timer = (_DEPLOY / "menso-backup.timer").read_text().splitlines()
        for line in ("Type=oneshot", "User=menso", "Group=menso", "NoNewPrivileges=yes", "UMask=0077",
                     "BindsTo=var-lib-menso.mount", "After=var-lib-menso.mount"):
            self.assertIn(line, service)
        start, = (line.removeprefix("ExecStart=") for line in service if line.startswith("ExecStart="))
        python, no_bytecode, job, *args = shlex.split(start)
        self.assertTrue(Path(python).is_absolute())
        self.assertEqual(no_bytecode, "-B")
        self.assertEqual(Path(job).name, _JOB.name)
        self.assertEqual(dict(zip(args[::2], args[1::2], strict=True)), {
            "--mount": "/var/lib/menso", "--uuid": "${MENSO_DATA_UUID}",
            "--database": "/var/lib/menso/memory.sqlite3", "--bucket": "${MENSO_BACKUP_BUCKET}",
            "--prefix": "${MENSO_BACKUP_PREFIX}",
        })
        self.assertNotIn("Restart=on-failure", service)
        self.assertIn("OnCalendar=*-*-* 00/4:00:00 UTC", timer)
        self.assertIn("Unit=menso-backup.service", timer)
        self.assertIn("Persistent=false", timer)

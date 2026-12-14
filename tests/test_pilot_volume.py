from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


_DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "linux"
_CHECK = _DEPLOY / "check_data_volume.py"
_UUID = "12345678-4321-4321-4321-123456789abc"
_OTHER_UUID = "87654321-4321-4321-4321-123456789abc"


class PilotVolumeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.mount = self.root / "volume"
        self.mount.mkdir()
        self.database = self.mount / "memory.sqlite3"

    def probe(self, target, uuid):
        database = self.database
        existed = database.exists()
        original = database.read_bytes() if existed else None
        launch = self.root / "server-launched"

        def findmnt(args, **kwargs):
            self.assertEqual(args, ["/usr/bin/findmnt", "--kernel", "--list", "--json",
                                    "--output", "TARGET,UUID", "--target",
                                    str(database if existed else self.mount)])
            if target is None:
                raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 0, json.dumps({
                "filesystems": [{"target": str(target), "uuid": uuid}],
            }))

        argv = [str(_CHECK), "--mount", str(self.mount), "--uuid", _UUID, "--database", str(database)]
        with patch.object(sys, "argv", argv), \
                patch.object(subprocess, "run", side_effect=findmnt), \
                redirect_stderr(StringIO()) as stderr:
            # Model systemd's sequencing: only execute the server after a successful pre-start.
            try:
                code = runpy.run_path(str(_CHECK))["main"]()
            except SystemExit as error:
                code = error.code
            if code == 0:
                launch.touch()
                database.touch()
        self.assertEqual(launch.exists(), code == 0)
        self.assertEqual(database.exists(), existed or code == 0)
        if existed and code != 0:
            self.assertEqual(database.read_bytes(), original)
        self.assertFalse((self.root / "escaped.sqlite3").exists())
        return code, stderr.getvalue()

    def test_exact_mount_with_expected_uuid_allows_start(self):
        self.assertEqual(self.probe(self.mount, _UUID), (0, ""))

    def test_containing_mount_is_not_an_exact_mount(self):
        code, diagnostic = self.probe(self.root, _UUID)
        self.assertNotEqual(code, 0)
        self.assertIn("not the exact mount point", diagnostic)

    def test_wrong_uuid_blocks_start(self):
        code, diagnostic = self.probe(self.mount, _OTHER_UUID)
        self.assertNotEqual(code, 0)
        self.assertIn("UUID mismatch", diagnostic)

    def test_database_symlink_cannot_escape(self):
        self.database.symlink_to(self.root / "escaped.sqlite3")
        code, diagnostic = self.probe(self.mount, _UUID)
        self.assertNotEqual(code, 0)
        self.assertIn("database must resolve", diagnostic)

    def test_existing_database_mounted_separately_blocks_start(self):
        self.database.write_bytes(b"synthetic database placeholder")
        code, diagnostic = self.probe(self.database, _UUID)
        self.assertNotEqual(code, 0)
        self.assertIn("not the exact mount point", diagnostic)

    def test_unavailable_mount_info_or_uuid_blocks_start(self):
        for target in (None, self.mount):
            with self.subTest(target=target):
                code, diagnostic = self.probe(target, None)
                self.assertNotEqual(code, 0)
                self.assertIn("cannot verify", diagnostic)

    def test_missing_findmnt_fails_closed_without_changing_existing_database(self):
        original = b"synthetic database placeholder\n"
        self.database.write_bytes(original)
        argv = [
            str(_CHECK), "--mount", str(self.mount), "--uuid", _UUID,
            "--database", str(self.database),
        ]
        stderr = StringIO()
        with (
            patch.object(sys, "argv", argv),
            patch.object(subprocess, "run", side_effect=FileNotFoundError),
            redirect_stderr(stderr),
        ):
            self.assertEqual(runpy.run_path(str(_CHECK))["main"](), 1)
        self.assertEqual(
            stderr.getvalue(),
            f"MenSo volume check: {self.database}: cannot verify the live mount with findmnt.\n",
        )
        self.assertEqual(self.database.read_bytes(), original)

    def test_unit_checks_the_same_database_used_by_menso(self):
        lines = (_DEPLOY / "menso.service").read_text().splitlines()
        pre = shlex.split(next(line.removeprefix("ExecStartPre=") for line in lines if line.startswith("ExecStartPre=")))
        start = shlex.split(next(line.removeprefix("ExecStart=") for line in lines if line.startswith("ExecStart=")))
        database = Path(start[start.index("--database") + 1])
        self.assertTrue(pre[0].startswith("/"))
        self.assertEqual(Path(pre[2]).name, _CHECK.name)
        self.assertEqual(pre[pre.index("--database") + 1], str(database))
        self.assertEqual(pre[pre.index("--mount") + 1], str(database.parent))
        self.assertIn("BindsTo=var-lib-menso.mount", lines)
        self.assertIn("After=var-lib-menso.mount", lines)
        self.assertIn("User=menso", lines)
        self.assertIn("NoNewPrivileges=yes", lines)
        for flag in ("--project-dir", "--http-auth-verifier", "--http-bind-opencode-chat"):
            self.assertIn(flag, start)
        self.assertEqual(start[start.index("--transport") + 1], "streamable-http")

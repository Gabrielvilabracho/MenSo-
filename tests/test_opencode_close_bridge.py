import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from menso import MemoryStore, SessionContext


_BRIDGE = Path(__file__).resolve().parents[1] / "plugin/opencode/bridge.py"
_FIRST = "ses_123456abcdef00000000000001"
_SECOND = "ses_123456abcdef00000000000002"
_UNKNOWN = "ses_123456abcdef00000000000003"


class OpenCodeCloseBridgeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-close-")
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.project = self.home / "project"
        self.other = self.home / "other"
        self.config = self.home / ".config/menso"
        self.db = self.home / "memory.sqlite3"
        for directory in (self.project, self.other, self.config):
            directory.mkdir(parents=True)

    def permit(self, operation, *, project_key="fixture"):
        config = self.config / f"opencode-{operation}.json"
        config.write_text(json.dumps({
            str(self.project): {"database": str(self.db), "project": project_key},
        }))
        config.chmod(0o600)
        return config

    def call(self, operation, session_id=_FIRST, **extra):
        request = {"directory": str(self.project), "sessionID": session_id, **extra}
        return subprocess.run(
            [sys.executable, "-I", "-B", str(_BRIDGE), operation], input=json.dumps(request),
            env={"HOME": str(self.home)}, cwd=self.home, text=True, capture_output=True, timeout=5,
        )

    def test_close_only_conversation_and_preserve_summary_and_original_timestamp(self):
        self.permit("close")
        for session_id, title in ((_FIRST, "Handoff A"), (_SECOND, "Handoff B")):
            MemoryStore(self.db, SessionContext("fixture", session_id)).mem_session_summary(title)
        result = self.call("close")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["session_id"], _FIRST)
        self.assertTrue(receipt["ended_at"])
        before_repeat = self.db.read_bytes()
        repeated = self.call("close")
        self.assertEqual((repeated.returncode, repeated.stdout, repeated.stderr), (0, result.stdout, ""))
        self.assertEqual(self.db.read_bytes(), before_repeat)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT id, summary, ended_at FROM sessions ORDER BY id").fetchall(),
                             [(_FIRST, "Handoff A", receipt["ended_at"]), (_SECOND, "Handoff B", None)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations").fetchone(), (2,))

    def test_permissions_are_independent_and_denials_preserve_bytes(self):
        self.permit("capture")
        MemoryStore(self.db, SessionContext("fixture", _FIRST)).mem_save("Fixture", "Synthetic")
        before = self.db.read_bytes()
        opts = self.permit("close")
        opts.unlink()
        denied = self.call("close")
        self.assertEqual((denied.returncode, denied.stdout, denied.stderr), (2, "", ""))
        self.assertEqual(self.db.read_bytes(), before)
        (self.config / "opencode-capture.json").unlink()
        opts = self.permit("close")
        capture = self.call("record", inboxID="msg_123456abcdef00000000000001", text="Not authorized")
        self.assertEqual((capture.returncode, capture.stdout, capture.stderr), (2, "", ""))
        for denial, code in (
            (self.call("close", _UNKNOWN), 3),
            (self.call("close", directory=str(self.other)), 2),
            (self.call("close", database=str(self.home / "decoy.sqlite3")), 1),
            (self.call("close", project="override"), 1),
        ):
            self.assertEqual((denial.returncode, denial.stdout, denial.stderr), (code, "", ""))
        self.assertFalse((self.home / "decoy.sqlite3").exists())
        self.assertEqual(self.db.read_bytes(), before)
        opts.chmod(0o644)
        self.assertEqual(self.call("close").returncode, 2)
        self.assertEqual(self.db.read_bytes(), before)
        opts = self.permit("close", project_key="foreign")
        self.assertEqual(self.call("close").returncode, 3)
        self.assertEqual(self.db.read_bytes(), before)

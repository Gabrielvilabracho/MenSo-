from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from menso import MemoryStore, SessionContext


_COMMAND = Path(__file__).resolve().parents[1] / "deploy/linux/backup_sqlite.py"
_QUERY = "backupfixture"


class PilotSQLiteBackupTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.source = self.root / "source ?#.sqlite3"
        self.destination_dir = self.root / "destination"
        self.destination_dir.mkdir()
        self.destination = self.destination_dir / "backup.sqlite3"
        self.context = SessionContext("pilot-fixture", "fixture-session")
        self.menso = MemoryStore(self.source, self.context)
        self.argv = [str(_COMMAND), "--source", str(self.source), "--destination", str(self.destination)]

    def command(self):
        return subprocess.run([sys.executable, "-B", *self.argv], capture_output=True, text=True, timeout=15)

    def test_repeated_path_options_are_rejected_without_publishing(self):
        self.menso.mem_save(_QUERY, "Original source.")
        other_source = self.root / "other.sqlite3"
        MemoryStore(other_source, self.context).mem_save(_QUERY, "Other source.")
        other_destination = self.destination_dir / "other.sqlite3"
        before = {
            path: hashlib.sha256(path.read_bytes()).digest()
            for path in (self.source, other_source)
        }
        for option, value in (("--source", other_source), ("--destination", other_destination)):
            with self.subTest(option=option):
                result = subprocess.run(
                    [sys.executable, "-B", *self.argv, option, str(value)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertIn(f"{option} must be specified exactly once", result.stderr)
                self.assertEqual(list(self.destination_dir.iterdir()), [])
                for path, digest in before.items():
                    self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), digest)

    def assert_published(self, *expected):
        result = self.command()
        self.assertEqual((result.returncode, result.stderr), (0, ""), result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "path": str(self.destination), "sha256": hashlib.sha256(self.destination.read_bytes()).hexdigest(),
        })
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o600)
        self.assertEqual(set(self.destination_dir.iterdir()), {self.destination})
        with closing(sqlite3.connect(self.destination.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
        recovered = MemoryStore(self.destination, self.context)
        observations = recovered.mem_search(_QUERY)
        self.assertCountEqual([(row["id"], row["content"]) for row in observations], expected)
        self.assertEqual([row["summary"] for row in recovered.mem_context()["sessions"]], ["Fixture checkpoint."])

    def test_backup_can_be_opened_in_menso_and_preserves_source(self):
        note = self.menso.mem_save(_QUERY, "First fixture note.")
        self.menso.mem_session_summary("Fixture checkpoint.")
        before = (self.source.stat().st_ino, self.source.read_bytes())
        self.assert_published((note, "First fixture note."))
        self.assertEqual((self.source.stat().st_ino, self.source.read_bytes()), before)

    def test_wal_only_committed_note_is_copied(self):
        with closing(sqlite3.connect(self.source)) as guard:
            self.assertEqual(guard.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            first = self.menso.mem_save(_QUERY, "First fixture note.")
            self.menso.mem_session_summary("Fixture checkpoint.")
            self.assertEqual(guard.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))
            guard.execute("BEGIN")
            self.assertEqual(guard.execute("SELECT id FROM observations WHERE kind='memory'").fetchall(), [(first,)])
            second = self.menso.mem_save(_QUERY, " WAL-only fixture note.")
            self.assertEqual({row["id"] for row in self.menso.mem_search(_QUERY)}, {first, second})
            diagnostic = self.root / "diagnostic.sqlite3"
            shutil.copyfile(self.source, diagnostic)  # Main-only control, not the backup source.
            with closing(sqlite3.connect(diagnostic.as_uri() + "?mode=ro&immutable=1", uri=True)) as main_only:
                self.assertEqual(main_only.execute("SELECT id FROM observations WHERE kind='memory'").fetchall(),
                                 [(first,)])
            paths = [self.source, self.source.with_name(self.source.name + "-wal")]
            before = [(p.stat().st_ino, p.read_bytes()) for p in paths]
            self.assert_published((first, "First fixture note."), (second, " WAL-only fixture note."))
            self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in paths], before)

    def test_existing_destination_or_symlink_is_not_replaced(self):
        self.menso.mem_save(_QUERY, "Fixture note.")
        self.destination.write_bytes(b"existing fixture")
        failed = self.command()
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, "")
        self.assertIn("already exists", failed.stderr)
        self.assertEqual(self.destination.read_bytes(), b"existing fixture")
        self.destination.unlink()
        target = self.root / "missing-target"
        self.destination.symlink_to(target)
        failed = self.command()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("already exists", failed.stderr)
        self.assertTrue(self.destination.is_symlink())
        self.assertFalse(target.exists())
        self.assertEqual(set(self.destination_dir.iterdir()), {self.destination})

    def test_missing_source_is_not_created(self):
        failed = self.command()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("open source read-only", failed.stderr)
        self.assertFalse(self.source.exists())
        self.assertEqual(list(self.destination_dir.iterdir()), [])

    def test_hash_failure_never_publishes_and_does_not_log_payload(self):
        self.menso.mem_save(_QUERY, "Fixture note.")
        before = self.source.read_bytes()
        main = runpy.run_path(str(_COMMAND))["main"]
        with (patch.object(sys, "argv", self.argv),
              patch.object(hashlib, "file_digest", side_effect=OSError("private payload fixture")) as digest,
              redirect_stdout(io.StringIO()) as stdout,
              redirect_stderr(io.StringIO()) as stderr):
            self.assertNotEqual(main(), 0)
        digest.assert_called_once()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("calculate backup SHA-256", stderr.getvalue())
        self.assertNotIn("private payload fixture", stderr.getvalue())
        self.assertEqual(list(self.destination_dir.iterdir()), [])
        self.assertEqual(self.source.read_bytes(), before)

    def test_file_created_at_publication_is_not_overwritten(self):
        self.menso.mem_save(_QUERY, "Fixture note.")
        real_link = os.link

        def claim_destination(source, target, **kwargs):
            self.destination.write_bytes(b"concurrent fixture")
            return real_link(source, target, **kwargs)

        main = runpy.run_path(str(_COMMAND))["main"]
        with (patch.object(sys, "argv", self.argv), patch.object(os, "link", side_effect=claim_destination),
              redirect_stderr(io.StringIO()) as stderr):
            self.assertNotEqual(main(), 0)
        self.assertIn("already exists", stderr.getvalue())
        self.assertEqual(self.destination.read_bytes(), b"concurrent fixture")
        self.assertEqual(set(self.destination_dir.iterdir()), {self.destination})

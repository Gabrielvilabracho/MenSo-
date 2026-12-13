import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from menso import MemoryStore, SessionContext


_REPO = Path(__file__).resolve().parents[1]
_LEGACY_SCHEMA = Path(__file__).parent / "fixtures" / "schema_before_user_prompts.sql"


class MemExchangeCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="menso-exchange-cli-")))
        self.source = self.root / "source.sqlite3"
        self.destination = self.root / "destination.sqlite3"
        self.document = self.root / "exchange.json"

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-m", "menso.exchange", *map(str, args)],
            cwd=self.root, env={**os.environ, "PYTHONPATH": str(_REPO), "HOME": str(self.root)},
            text=True, capture_output=True, timeout=10,
        )

    def assert_success(self, result, text):
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, text + "\n", ""))

    def assert_failure(self, result, diagnostic):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn(diagnostic, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def make_legacy(self, path, *memories):
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(_LEGACY_SCHEMA.read_text(encoding="utf-8"))
            for project, title, content in memories:
                session = f"session-{project}"
                db.execute("INSERT INTO sessions (id, project) VALUES (?, ?)", (session, project))
                db.execute("INSERT INTO observations (session_id, title, content) VALUES (?, ?, ?)",
                           (session, title, content))

    def export(self, project="atlas"):
        return self.cli("export", "--database", self.source, "--project", project, "--output", self.document)

    def load(self, project="atlas"):
        return self.cli("import", "--database", self.destination, "--project", project, "--input", self.document)

    def test_explicit_migrate_export_import_and_reimport(self):
        self.make_legacy(self.source, ("atlas", "Telescopio", "Texto privado"),
                         ("delta", "Telescopio ajeno", "No exportar"))
        self.make_legacy(self.destination)
        for path in (self.source, self.destination):
            self.assert_success(self.cli("migrate", "--database", path), "UUID migration complete.")
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observation_uuids").fetchone(), (2,))
        source_before = self.source.read_bytes()

        self.assert_success(self.export(), "Export complete.")
        self.assertEqual(stat.S_IMODE(self.document.stat().st_mode), 0o600)
        document_before = self.document.read_bytes()
        self.assertEqual([row["title"] for row in json.loads(document_before)["memories"]], ["Telescopio"])
        self.assert_success(self.load(), "Inserted: 1; skipped: 0")
        store = MemoryStore(self.destination, SessionContext("atlas", "reader"))
        self.assertEqual([row["title"] for row in store.mem_search("telescopio")], ["Telescopio"])
        dest_before = self.destination.read_bytes()

        self.assert_success(self.load(), "Inserted: 0; skipped: 1")
        self.assertEqual(self.destination.read_bytes(), dest_before)
        self.assertEqual(self.source.read_bytes(), source_before)
        self.assertEqual(self.document.read_bytes(), document_before)

    def test_wrong_project_and_existing_output_leave_files_unchanged(self):
        self.make_legacy(self.source, ("atlas", "Title", "Private source text"))
        self.make_legacy(self.destination)
        for path in (self.source, self.destination):
            self.assert_success(self.cli("migrate", "--database", path), "UUID migration complete.")
        self.assert_success(self.export(), "Export complete.")
        before = tuple(path.read_bytes() for path in (self.source, self.destination, self.document))

        wrong = self.load("delta")
        self.assert_failure(wrong, "Import project does not match the destination project")
        occupied = self.export()
        self.assert_failure(occupied, "Export destination already exists")
        self.assertNotIn("Private source text", wrong.stderr + occupied.stderr)
        self.assertEqual(tuple(path.read_bytes() for path in (self.source, self.destination, self.document)), before)

    def test_export_and_import_do_not_migrate_and_migrate_does_not_create(self):
        self.assert_failure(self.cli("migrate", "--database", self.source), "database")
        self.assertFalse(self.source.exists())
        self.make_legacy(self.source, ("atlas", "Title", "Private source text"))
        self.make_legacy(self.destination)
        source_before, dest_before = self.source.read_bytes(), self.destination.read_bytes()

        self.assert_failure(self.export(), "missing portable UUIDs")
        self.assertFalse(self.document.exists())
        self.document.write_text('{"format_version": 1, "project": "atlas", "memories": []}', encoding="utf-8")
        self.assert_failure(self.load(), "requires the UUID migration")
        self.assertEqual((self.source.read_bytes(), self.destination.read_bytes()), (source_before, dest_before))

    def test_required_flags_and_migration_help(self):
        decoy = self.root / ".menso"
        decoy.mkdir()
        (decoy / "config.json").write_text('{"project":"atlas"}', encoding="utf-8")
        for args, flag in (
            (("migrate",), "--database"),
            (("export", "--database", self.source, "--output", self.document), "--project"),
            (("export", "--database", self.source, "--project", "atlas"), "--output"),
            (("import", "--database", self.destination, "--project", "atlas"), "--input"),
            (("import", "--database", self.destination, "--input", self.document), "--project"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assert_failure(result, flag)
        help_result = self.cli("migrate", "--help")
        self.assertEqual((help_result.returncode, help_result.stderr), (0, ""))
        self.assertIn("all projects", help_result.stdout)
        for path in (self.source, self.destination, self.document):
            self.assertFalse(path.exists())

    def test_sqlite_failure_reports_safe_diagnostic_and_does_not_expose_text(self):
        self.make_legacy(self.source, ("atlas", "Title", "Private source text"))
        self.make_legacy(self.destination)
        for path in (self.source, self.destination):
            self.assert_success(self.cli("migrate", "--database", path), "UUID migration complete.")
        self.assert_success(self.export(), "Export complete.")
        with closing(sqlite3.connect(self.destination)) as db, db:
            db.execute("""
                CREATE TRIGGER reject_import BEFORE INSERT ON observations
                BEGIN SELECT RAISE(FAIL, 'Private trigger diagnostic'); END
            """)
        before = self.destination.read_bytes()

        result = self.load()

        self.assert_failure(result, "Import could not complete the database operation")
        self.assertNotIn("Private trigger diagnostic", result.stderr)
        self.assertNotIn("Private source text", result.stderr)
        self.assertEqual(self.destination.read_bytes(), before)

    def test_repeated_explicit_options_are_rejected_without_writes(self):
        self.make_legacy(self.source, ("atlas", "Garden note", "Fictional note"))
        self.make_legacy(self.destination)
        for path in (self.source, self.destination):
            self.assert_success(self.cli("migrate", "--database", path), "UUID migration complete.")
        self.assert_success(self.export(), "Export complete.")

        missing = self.root / "missing.sqlite3"
        new_output = self.root / "unexpected.json"
        missing_input = self.root / "missing.json"
        paths = (self.source, self.destination, self.document)
        before = {path: path.read_bytes() for path in paths}
        cases = (
            ("--database", ("migrate", "--database", missing, "--database", self.source)),
            ("--project", ("export", "--database", self.source, "--project", "delta",
                           "--project=atlas", "--output", new_output)),
            ("--output", ("export", "--database", self.source, "--project", "atlas",
                          "--output", self.document, "--output", new_output)),
            ("--input", ("import", "--database", self.destination, "--project", "atlas",
                         "--input", missing_input, "--input", self.document)),
        )
        for flag, args in cases:
            with self.subTest(flag=flag):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assert_failure(result, flag)
                self.assertEqual({path: path.read_bytes() for path in paths}, before)
                self.assertFalse(missing.exists())
                self.assertFalse(missing_input.exists())
                self.assertFalse(new_output.exists())

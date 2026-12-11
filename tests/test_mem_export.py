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
from unittest.mock import patch

from menso import MemoryStore, SessionContext
from menso.storage import SQLiteStorage


_LEGACY_SCHEMA = Path(__file__).parent / "fixtures" / "schema_before_user_prompts.sql"


class MemExportTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-export-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "source.sqlite3"
        self.destination = self.root / "export.json"
        self.storage = SQLiteStorage(self.source)
        self.store = MemoryStore(self.source, SessionContext("atlas", "writer", capture_user_prompts=True))

    def files(self):
        return {path.name for path in self.root.iterdir()}

    def test_exports_only_current_project_memories_from_checkpointed_wal(self):
        first = self.store.mem_save("Old title", "Old version")
        second = self.store.mem_save("  Título idéntico al original  ", "Texto\r\n🙂\t  ")
        self.store.mem_update(first, title="Current title", content="Current body")
        self.store.mem_session_summary("Private session summary")
        self.store.record_user_prompt("prompt", "Captured text")
        MemoryStore(self.source, SessionContext("delta", "other")).mem_save("Other title", "Other body")
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("""
                INSERT INTO observations (session_id, title, content, kind)
                VALUES ('writer', 'Ambiguous title', 'Ambiguous text', 'ambiguous')
            """)
            db.execute("UPDATE observations SET created_at = ? WHERE id IN (?, ?)",
                       ("2026-01-15 09:00:00", first, second))
            uuids = dict(db.execute("SELECT observation_id, uuid FROM observation_uuids"))
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        before = self.source.read_bytes()
        self.assertEqual(self.files(), {"source.sqlite3"})

        self.storage.export_project_memories("atlas", self.destination)
        repeat = self.root / "repeat.json"
        self.storage.export_project_memories("atlas", repeat)

        self.assertEqual(json.loads(self.destination.read_text(encoding="utf-8")), {
            "format_version": 1,
            "project": "atlas",
            "memories": [
                {"uuid": uuids[first], "title": "Current title", "content": "Current body",
                 "created_at": "2026-01-15 09:00:00"},
                {"uuid": uuids[second], "title": "  Título idéntico al original  ", "content": "Texto\r\n🙂\t  ",
                 "created_at": "2026-01-15 09:00:00"},
            ],
        })
        self.assertEqual(self.destination.read_bytes(), repeat.read_bytes())
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.files(), {"source.sqlite3", "export.json", "repeat.json"})

    def test_exports_empty_list_without_creating_uuid_table(self):
        self.store.mem_session_summary("Private summary only")
        before = self.source.read_bytes()

        self.storage.export_project_memories("atlas", self.destination)

        self.assertEqual(json.loads(self.destination.read_text(encoding="utf-8")), {
            "format_version": 1, "project": "atlas", "memories": [],
        })
        self.assertEqual(self.source.read_bytes(), before)

    def test_missing_database_does_not_create_source_or_destination(self):
        with self.assertRaisesRegex(FileNotFoundError, "source database"):
            self.storage.export_project_memories("atlas", self.destination)
        self.assertEqual(self.files(), set())

    def test_missing_uuid_fails_without_migrating_or_exporting(self):
        first = self.store.mem_save("Identified", "Text")
        missing = self.store.mem_save("Without identity", "More text")
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("DELETE FROM observation_uuids WHERE observation_id = ?", (missing,))
            self.assertIsNotNone(db.execute(
                "SELECT uuid FROM observation_uuids WHERE observation_id = ?", (first,)
            ).fetchone())
        before = self.source.read_bytes()
        with patch("menso.storage.uuid4", side_effect=AssertionError("Generated UUID")), \
                self.assertRaisesRegex(ValueError, "missing.*UUID"):
            self.storage.export_project_memories("atlas", self.destination)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.files(), {"source.sqlite3"})

    def test_legacy_rows_fail_without_classification_or_uuid_backfill(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript(_LEGACY_SCHEMA.read_text(encoding="utf-8"))
            db.execute("INSERT INTO sessions (id, project) VALUES ('old', 'atlas')")
            db.execute("INSERT INTO observations (session_id, title, content) VALUES ('old', 'Old', 'Text')")
        before = self.source.read_bytes()
        with patch("menso.storage.uuid4", side_effect=AssertionError("Generated UUID")), \
                self.assertRaisesRegex(ValueError, "missing.*UUID"):
            self.storage.export_project_memories("atlas", self.destination)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.files(), {"source.sqlite3"})

    def test_destination_is_private_even_with_permissive_or_restrictive_umask(self):
        self.store.mem_save("Title", "Content")
        for mask in (0o000, 0o777):
            with self.subTest(mask=mask):
                target = self.root / f"{mask:o}.json"
                previous = os.umask(mask)
                try:
                    self.storage.export_project_memories("atlas", target)
                finally:
                    os.umask(previous)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS file ACLs")
    def test_export_is_private_under_inherited_read_acl(self):
        self.store.mem_save("Title", "Private content")
        shared = self.root / "shared"
        shared.mkdir()
        acl = subprocess.run(
            ["/bin/chmod", "+a", "everyone allow read,file_inherit", str(shared)],
            capture_output=True, text=True,
        )
        if acl.returncode:
            self.skipTest(f"ACL setup unavailable: {acl.stderr.strip()}")
        target = shared / "export.json"
        before = self.source.read_bytes()
        dump = json.dump

        def verify_private_before_write(document, stream, **options):
            listing = subprocess.check_output(["/bin/ls", "-le", stream.name], text=True)
            self.assertNotIn("everyone inherited allow read", listing)
            return dump(document, stream, **options)

        with patch("menso.storage.json.dump", side_effect=verify_private_before_write):
            self.storage.export_project_memories("atlas", target)

        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        listing = subprocess.check_output(["/bin/ls", "-le", str(target)], text=True)
        self.assertNotIn("everyone inherited allow read", listing)
        self.assertEqual(self.source.read_bytes(), before)

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS file ACL handling")
    def test_acl_removal_failure_writes_nothing(self):
        self.store.mem_save("Title", "Private content")
        before = self.source.read_bytes()
        files_before = self.files()

        for failure in (OSError("injected exec failure"), subprocess.CalledProcessError(1, "/bin/chmod")):
            with self.subTest(failure=type(failure).__name__), \
                    patch("menso.storage.subprocess.run", side_effect=failure) as strip, \
                    patch("menso.storage.json.dump") as serialize, \
                    patch("menso.storage.os.link") as publish:
                with self.assertRaisesRegex(OSError, "Could not remove inherited access from the export"):
                    self.storage.export_project_memories("atlas", self.destination)
                strip.assert_called_once()
                serialize.assert_not_called()
                publish.assert_not_called()
                self.assertEqual(self.files(), files_before)
                self.assertEqual(self.source.read_bytes(), before)

    def test_existing_destination_or_dangling_symlink_is_not_replaced(self):
        self.store.mem_save("Title", "Content")
        before = self.source.read_bytes()
        self.destination.write_bytes(b"keep this")
        link = self.root / "link.json"
        link_target = self.root / "not-created.json"
        link.symlink_to(link_target)
        prior_files = self.files()

        for path in (self.destination, link, self.source):
            with self.subTest(destination=path.name), self.assertRaises(FileExistsError):
                self.storage.export_project_memories("atlas", path)
        self.assertEqual(self.destination.read_bytes(), b"keep this")
        self.assertEqual(link.readlink(), link_target)
        self.assertFalse(link_target.exists())
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.files(), prior_files)

    def test_competing_publication_is_not_overwritten(self):
        self.store.mem_save("Title", "Content")
        before = self.source.read_bytes()
        link = os.link

        def publish_competitor(staged, destination, **options):
            self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
            self.assertEqual(json.loads(staged.read_bytes())["project"], "atlas")
            with destination.open("xb") as competitor:
                competitor.write(b"competing export")
            return link(staged, destination, **options)

        with patch("menso.storage.os.link", side_effect=publish_competitor), \
                self.assertRaises(FileExistsError):
            self.storage.export_project_memories("atlas", self.destination)

        self.assertEqual(self.destination.read_bytes(), b"competing export")
        self.assertEqual(self.files(), {"source.sqlite3", "export.json"})
        self.assertEqual(self.source.read_bytes(), before)

    def test_source_sidecar_paths_are_not_export_destinations(self):
        self.store.mem_save("Title", "Content")
        before = self.source.read_bytes()
        for suffix in ("-wal", "-shm", "-journal"):
            target = self.source.with_name(self.source.name + suffix)
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "source database sidecar"):
                self.storage.export_project_memories("atlas", target)
        self.assertEqual(self.files(), {"source.sqlite3"})
        self.assertEqual(self.source.read_bytes(), before)

    def test_mid_write_failure_leaves_no_partial_file(self):
        self.store.mem_save("Title", "Content")
        before = self.source.read_bytes()

        def partial_write(document, stream, **options):
            stream.write('{"format_version": 1, "memories": [')
            self.assertFalse(self.destination.exists())
            raise OSError("forced write failure")

        with patch("menso.storage.json.dump", side_effect=partial_write), \
                self.assertRaisesRegex(OSError, "forced write failure"):
            self.storage.export_project_memories("atlas", self.destination)
        self.assertEqual(self.files(), {"source.sqlite3"})
        self.assertEqual(self.source.read_bytes(), before)

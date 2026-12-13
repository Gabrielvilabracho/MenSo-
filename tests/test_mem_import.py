import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from menso import MemoryStore, SessionContext
from menso.storage import SQLiteStorage


class MemImportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="menso-import-")))
        self.source = root / "source.sqlite3"
        self.destination = root / "destination.sqlite3"
        self.document = root / "transfer.json"
        self.source_store = MemoryStore(
            self.source, SessionContext("atlas", "origin-session", capture_user_prompts=True)
        )
        self.destination_store = MemoryStore(self.destination, SessionContext("atlas", "local-session"))
        self.destination_storage = SQLiteStorage(self.destination)

    def write_document(self, *rows, project="atlas"):
        self.document.write_text(json.dumps({
            "format_version": 1, "project": project, "memories": rows,
        }), encoding="utf-8")

    def memory(self, **overrides):
        return {
            "uuid": str(uuid4()), "title": "Imported telescope", "content": "Synthetic data",
            "created_at": "2026-01-15 09:00:00", **overrides,
        }

    def import_memories(self, project="atlas"):
        return self.destination_storage.import_project_memories(self.document, project)

    def snapshot(self):
        other = MemoryStore(self.destination, SessionContext("delta", "reader"))
        return (
            self.destination.read_bytes(),
            self.destination_store.mem_search("telescope"),
            self.destination_store.mem_context(),
            other.mem_search("telescope"),
        )

    def test_round_trip_preserves_exact_fields_and_assigns_new_local_id_and_session(self):
        source_id = self.source_store.mem_save("Old telescope", "Previous version")
        title, content = "  Telescopio único  ", "Texto\r\n🙂\t  \0"
        created_at = "2026-01-15T09:00:00.123+01:00"
        self.source_store.mem_update(source_id, title=title, content=content)
        self.source_store.mem_session_summary("Private summary")
        self.source_store.record_user_prompt("prompt", "Private prompt")
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE observations SET created_at = ? WHERE id = ?", (created_at, source_id))
            original_uuid = db.execute(
                "SELECT uuid FROM observation_uuids WHERE observation_id = ?", (source_id,)
            ).fetchone()[0]
        before_source = self.source.read_bytes()
        SQLiteStorage(self.source).export_project_memories("atlas", self.document)
        local_id = self.destination_store.mem_save("Local one", "Untouched")
        self.assertEqual(source_id, local_id)

        self.assertEqual(self.import_memories(), {"inserted": 1, "skipped": 0})

        result, = self.destination_store.mem_search("escopio")
        self.assertNotEqual(result["id"], source_id)
        self.assertEqual(result, {"id": result["id"], "title": title, "content": content,
                                  "created_at": created_at})
        self.assertEqual(self.destination_store.mem_get_observation(local_id)["title"], "Local one")
        with closing(sqlite3.connect(self.destination)) as db:
            row, = db.execute("""
                SELECT u.uuid, o.kind, s.id, s.project, s.summary
                FROM observation_uuids AS u JOIN observations AS o ON o.id = u.observation_id
                JOIN sessions AS s ON s.id = o.session_id WHERE o.id = ?
            """, (result["id"],))
            self.assertEqual(row[:2], (original_uuid, "memory"))
            self.assertNotIn(row[2], {"origin-session", "local-session"})
            self.assertEqual(row[3:], ("atlas", None))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone(), (2,))
            for table in ("observation_versions", "user_prompts"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone(), (0,))
        self.assertEqual(self.source.read_bytes(), before_source)

    def test_repeat_and_empty_import_do_not_change_destination(self):
        self.destination_store.mem_save("Local telescope", "Untouched")
        self.write_document(self.memory())
        self.assertEqual(self.import_memories(), {"inserted": 1, "skipped": 0})
        before = self.snapshot()

        self.assertEqual(self.import_memories(), {"inserted": 0, "skipped": 1})
        self.assertEqual(self.snapshot(), before)
        self.write_document()
        self.assertEqual(self.import_memories(), {"inserted": 0, "skipped": 0})
        self.assertEqual(self.snapshot(), before)

    def test_missing_and_unmigrated_destination_are_not_created_or_migrated(self):
        self.write_document(self.memory())
        with self.assertRaisesRegex(FileNotFoundError, "destination database"):
            self.import_memories()
        self.assertFalse(self.destination.exists())

        self.destination_store.mem_session_summary("Synthetic")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "UUID migration"):
            self.import_memories()
        self.assertEqual(self.snapshot(), before)

    def test_rejects_wrong_project_and_uuid_conflicts_without_revealing_data(self):
        self.destination_store.mem_save("Local telescope", "Untouched")
        MemoryStore(self.destination, SessionContext("delta", "other")).mem_save(
            "Foreign telescope", "Hidden content"
        )
        with closing(sqlite3.connect(self.destination)) as db:
            uuids = dict(db.execute("""
                SELECT s.project, u.uuid FROM observation_uuids AS u
                JOIN observations AS o ON o.id = u.observation_id
                JOIN sessions AS s ON s.id = o.session_id
            """))
        before = self.snapshot()
        self.write_document(self.memory(), project="delta")
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.import_memories()
        self.assertEqual(self.snapshot(), before)

        for owner in ("atlas", "delta"):
            with self.subTest(owner=owner):
                self.write_document(self.memory(), self.memory(uuid=uuids[owner]))
                with self.assertRaisesRegex(ValueError, r"^Memory UUID conflict"):
                    self.import_memories()
                self.assertEqual(self.snapshot(), before)

    def test_invalid_second_row_and_duplicate_uuid_never_insert_first_row(self):
        self.destination_store.mem_save("Local telescope", "Untouched")
        first = self.memory()
        before = self.snapshot()
        for invalid in (
            self.memory(uuid="not a UUID"), self.memory(content=17), self.memory(id=1),
            {key: value for key, value in self.memory().items() if key != "created_at"},
            self.memory(title="\ud800"), self.memory(uuid=first["uuid"].upper()),
        ):
            with self.subTest(invalid=invalid):
                self.write_document(first, invalid)
                with self.assertRaises(ValueError):
                    self.import_memories()
                self.assertEqual(self.snapshot(), before)

    def test_blank_second_row_is_rejected_before_opening_write_transaction(self):
        self.destination_store.mem_save("Local telescope", "Untouched")
        first = self.memory()
        before = self.snapshot()

        for field, value in (("title", ""), ("content", " \t")):
            with self.subTest(field=field):
                second = self.memory(**{field: value})
                self.write_document(first, second)
                with patch.object(self.destination_storage, "_write_transaction",
                                  wraps=self.destination_storage._write_transaction) as transaction:
                    with self.assertRaisesRegex(ValueError, rf"{field} must be a non-empty string"):
                        self.import_memories()
                    transaction.assert_not_called()
                self.assertEqual(self.snapshot(), before)

    def test_invalid_json_envelopes_do_not_write(self):
        self.destination_store.mem_save("Local telescope", "Untouched")
        before = self.snapshot()
        for invalid in (
            b"\xff", b"{", b'{"format_version":true,"project":"atlas","memories":[]}',
            b'{"format_version":2,"project":"atlas","memories":[]}',
            b'{"format_version":1,"project":"atlas","project":"atlas","memories":[]}',
            b'{"format_version":1,"project":"atlas","memories":{}}',
        ):
            with self.subTest(invalid=invalid):
                self.document.write_bytes(invalid)
                with self.assertRaises(ValueError):
                    self.import_memories()
                self.assertEqual(self.snapshot(), before)

    def test_sql_failure_after_first_insert_rolls_back_rows_session_uuids_and_search(self):
        self.destination_store.mem_save("Local telescope", "Untouched")
        self.write_document(self.memory(), self.memory(title="Second telescope"))
        with closing(sqlite3.connect(self.destination)) as db, db:
            db.execute("""
                CREATE TRIGGER reject_second_import BEFORE INSERT ON observations
                WHEN new.title = 'Second telescope'
                BEGIN
                    SELECT CASE WHEN NOT EXISTS (
                        SELECT 1 FROM observations AS o JOIN observation_uuids AS u
                        ON u.observation_id = o.id WHERE o.title = 'Imported telescope'
                    ) THEN RAISE(FAIL, 'first UUID not inserted') END;
                    SELECT RAISE(FAIL, 'forced second insertion failure');
                END
            """)
        before = self.snapshot()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "forced second insertion failure"):
            self.import_memories()
        self.assertEqual(self.snapshot(), before)

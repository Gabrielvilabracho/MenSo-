import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from menso import MemoryStore, SessionContext
from menso.storage import SQLiteStorage


_LEGACY_SCHEMA = Path(__file__).parent / "fixtures" / "schema_before_user_prompts.sql"


class MemPortableUuidTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-portable-uuid-")
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "memory.sqlite3"
        self.store = MemoryStore(self.path, SessionContext("project", "writer"))
        self.storage = SQLiteStorage(self.path)

    def seed_legacy(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_LEGACY_SCHEMA.read_text(encoding="utf-8"))
            db.executemany("INSERT INTO sessions (id, project, summary) VALUES (?, ?, ?)", [
                ("owner", "project", "Legacy summary"),
                ("foreign", "other", None),
            ])
            db.executemany("""
                INSERT INTO observations (id, session_id, title, content, created_at)
                VALUES (?, ?, ?, ?, '2026-01-15 09:00:00')
            """, [
                (7, "owner", "First needle", "Shared text"),
                (12, "owner", "Session summary: project", "Legacy summary"),
                (35, "foreign", "Other needle", "Shared text"),
            ])

    def identities(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute("SELECT observation_id, uuid FROM observation_uuids"))

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return (
                db.execute("SELECT * FROM sessions ORDER BY id").fetchall(),
                db.execute("""
                    SELECT id, session_id, title, content, created_at FROM observations ORDER BY id
                """).fetchall(),
            )

    def schema(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT type, name, sql FROM sqlite_schema ORDER BY name").fetchall()

    def search_results(self):
        foreign = MemoryStore(self.path, SessionContext("other", "reader"))
        return (
            self.store.mem_search("needle"),
            self.store.mem_search("Sh"),
            self.store.mem_search("Legacy summary"),
            foreign.mem_search("needle"),
        )

    def test_new_memories_get_unique_uuids_but_summaries_do_not(self):
        first = self.store.mem_save("Session summary: project", "Ordinary memory")
        second = self.store.mem_save("Second", "Another memory")
        summary = self.store.mem_session_summary("Summary")
        ids = self.identities()

        self.assertEqual(set(ids), {first, second})
        self.assertNotEqual(ids[first], ids[second])
        for value in ids.values():
            self.assertEqual(str(UUID(value, version=4)), value)
        for observation_id in (first, second, summary):
            self.assertEqual(set(self.store.mem_get_observation(observation_id)),
                             {"id", "title", "content", "created_at"})
        with closing(sqlite3.connect(self.path)) as db, db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE observation_uuids SET uuid = ? WHERE observation_id = ?",
                           (ids[first], second))
        self.assertEqual(self.identities(), ids)

    def test_edit_preserves_the_original_uuid(self):
        observation_id = self.store.mem_save("First", "Before")
        before = self.identities()

        self.assertEqual(self.store.mem_update(observation_id, title="Second", content="After"),
                         {"id": observation_id, "updated": True})

        self.assertEqual(self.identities(), before)
        self.assertEqual(self.store.mem_search("After")[0]["id"], observation_id)
        self.assertEqual(self.store.mem_search("Before"), [])

    def test_explicit_migration_is_repeatable_and_keeps_data_and_search(self):
        self.seed_legacy()
        rows_before = self.rows()
        search_before = self.search_results()

        self.storage.migrate_observation_uuids()
        first = self.identities()
        migrated_bytes = self.path.read_bytes()
        self.storage.migrate_observation_uuids()

        self.assertEqual(set(first), {7, 35})
        self.assertNotEqual(first[7], first[35])
        for value in first.values():
            self.assertEqual(str(UUID(value, version=4)), value)
        self.assertEqual(self.identities(), first)
        self.assertEqual(self.path.read_bytes(), migrated_bytes)
        self.assertEqual(self.rows(), rows_before)
        self.assertEqual(self.search_results(), search_before)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(dict(db.execute("SELECT id, kind FROM observations")),
                             {7: "memory", 12: "ambiguous", 35: "memory"})

    def test_reads_do_not_upgrade_legacy_database_and_save_reuses_backfill(self):
        self.seed_legacy()
        before = self.path.read_bytes()
        schema_before = self.schema()

        self.assertEqual([row["id"] for row in self.search_results()[0]], [7])
        self.assertEqual(self.store.mem_get_observation(7)["id"], 7)
        self.assertEqual(self.store.mem_context()["observations"][0]["id"], 12)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.schema(), schema_before)

        new_id = self.store.mem_save("New note", "Synthetic")

        self.assertEqual(set(self.identities()), {7, 35, new_id})

    def test_failed_backfill_rolls_back_first_assignment_and_schema_on_both_paths(self):
        self.seed_legacy()
        schema_before = self.schema()
        rows_before = self.rows()
        search_before = self.search_results()
        bytes_before = self.path.read_bytes()
        connect = sqlite3.connect
        assignments = []

        class FailAfterAssignment(sqlite3.Connection):
            def execute(self, sql, parameters=(), /):
                result = super().execute(sql, parameters)
                if " ".join(sql.lower().split()).startswith("insert into observation_uuids"):
                    assignments.append(super().execute("SELECT COUNT(*) FROM observation_uuids").fetchone()[0])
                    raise sqlite3.OperationalError("forced UUID backfill failure")
                return result

        for migrate in (self.storage.migrate_observation_uuids,
                        lambda: self.store.mem_save("Not saved", "Synthetic")):
            with self.subTest(operation=migrate), patch(
                "menso.storage.sqlite3.connect",
                side_effect=lambda *args, **kwargs: connect(*args, factory=FailAfterAssignment, **kwargs),
            ), self.assertRaisesRegex(sqlite3.OperationalError, "forced UUID backfill failure"):
                migrate()
            self.assertEqual(self.path.read_bytes(), bytes_before)
            self.assertEqual(self.schema(), schema_before)
            self.assertEqual(self.rows(), rows_before)
            self.assertEqual(self.search_results(), search_before)
        self.assertEqual(assignments, [1, 1])

        self.storage.migrate_observation_uuids()
        self.assertEqual(set(self.identities()), {7, 35})

    def test_new_uuid_collision_rolls_back_backfill_and_new_memory(self):
        self.seed_legacy()
        before = self.path.read_bytes(), self.schema(), self.rows(), self.search_results()
        first = UUID("ba809f2e-ad51-4e31-bacd-382aaf72a674")
        second = UUID("0bcc91cf-fa6e-4e8a-b974-e3748c5cfa19")

        with patch("menso.storage.uuid4", side_effect=[first, second, first]) as generator:
            with self.assertRaisesRegex(sqlite3.IntegrityError, r"observation_uuids\.uuid"):
                self.store.mem_save("Retryable note", "Synthetic")
        self.assertEqual(generator.call_count, 3)
        self.assertEqual((self.path.read_bytes(), self.schema(), self.rows(), self.search_results()),
                         before)
        self.assertEqual(self.store.mem_search("Retryable"), [])

        saved = self.store.mem_save("Retryable note", "Synthetic")
        self.assertEqual(set(self.identities()), {7, 35, saved})
        self.assertEqual([row["id"] for row in self.store.mem_search("Retryable")], [saved])

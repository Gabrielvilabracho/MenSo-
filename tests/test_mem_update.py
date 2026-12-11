import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

from menso import MemoryStore, SessionClosedError, SessionContext, SessionProjectMismatch


_LEGACY_SCHEMA = Path(__file__).parent / "fixtures" / "schema_before_user_prompts.sql"


class MemUpdateTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-update-")
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "memory.sqlite3"
        self.original = self.store("owner", "original")
        self.editor = self.store("owner", "editor")

    def store(self, project, session):
        return MemoryStore(self.path, SessionContext(project, session))

    def test_title_and_content_edits_keep_identity_and_replace_search_matches(self):
        memory = self.original.mem_save("Old heading", "Old telescope")
        original_observation = self.original.mem_context()["observations"][0]
        self.original.mem_session_end()
        self.assertEqual(self.editor.mem_update(memory, title="New heading"), {"id": memory, "updated": True})
        self.assertEqual(self.editor.mem_update(memory, content="New microscope"), {"id": memory, "updated": True})
        self.assertEqual(self.editor.mem_search("Old heading"), [])
        self.assertEqual(self.editor.mem_search("telescope"), [])
        for query in ("New heading", "microscope", "sc"):
            self.assertEqual([row["id"] for row in self.editor.mem_search(query)], [memory])
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT id, session_id, created_at, title, content FROM observations").fetchone()
            self.assertEqual(row, (memory, "original", original_observation["created_at"],
                                   "New heading", "New microscope"))
            self.assertIsNotNone(db.execute("SELECT ended_at FROM sessions WHERE id = 'original'").fetchone()[0])
            self.assertIsNone(db.execute("SELECT ended_at FROM sessions WHERE id = 'editor'").fetchone()[0])
            versions = db.execute("""
                SELECT observation_id, editor_session_id, title, content, edited_at
                FROM observation_versions ORDER BY id
            """).fetchall()
        self.assertEqual([row[:4] for row in versions], [
            (memory, "editor", "Old heading", "Old telescope"),
            (memory, "editor", "New heading", "Old telescope"),
        ])
        for row in versions:
            datetime.fromisoformat(row[4])

    def test_rejects_protected_or_foreign_targets_and_closed_or_foreign_editors(self):
        same_title_memory = self.original.mem_save("Session summary: owner", "Normal observation")
        summary = self.original.mem_session_summary("Protected summary")
        foreign = self.store("other", "foreign")
        foreign_memory = foreign.mem_save("Foreign memory", "Foreign content")
        self.assertTrue(self.editor.mem_update(same_title_memory, content="Corrected memory")["updated"])
        self.editor.mem_session_end()
        before = self.path.read_bytes()
        for editor, memory, error in (
            (self.editor, same_title_memory, SessionClosedError),
            (self.store("owner", "foreign"), same_title_memory, SessionProjectMismatch),
            (self.store("new-project", "new-editor"), foreign_memory, ValueError),
            (self.store("owner", "open"), foreign_memory, ValueError),
            (self.store("owner", "open"), summary, ValueError),
            (self.store("owner", "open"), 999, ValueError),
        ):
            with self.subTest(memory=memory, error=error), self.assertRaises(error):
                editor.mem_update(memory, content="Denied")
            self.assertEqual(self.path.read_bytes(), before)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(dict(db.execute("SELECT id, kind FROM observations"))[summary], "session_summary")
        self.assertEqual(next(row["summary"] for row in self.original.mem_context()["sessions"]
                              if row["id"] == "original"), "Protected summary")

    def test_legacy_exact_summary_title_is_ambiguous_but_readable(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_LEGACY_SCHEMA.read_text(encoding="utf-8"))
            db.execute("INSERT INTO sessions (id, project, summary) VALUES ('original', 'owner', 'Second candidate')")
            db.executemany("INSERT INTO observations (id, session_id, title, content) VALUES (?, 'original', ?, ?)", [
                (1, "Session summary: owner", "First candidate"),
                (2, "Session summary: owner", "Second candidate"),
                (3, "session summary: owner", "Ordinary memory"),
                (4, "Session summary: other", "Another ordinary memory"),
                (5, "Session summary: owner ", "Ordinary memory with trailing space"),
            ])
        self.assertEqual({row["id"] for row in self.editor.mem_search("candidate")}, {1, 2})
        before = self.path.read_bytes()
        self.assertEqual(self.editor.mem_update(3, title="session summary: owner"), {"id": 3, "updated": False})
        self.assertEqual(self.path.read_bytes(), before)
        for memory in (1, 2):
            with self.assertRaises(ValueError):
                self.editor.mem_update(memory, content="Blocked")
            self.assertEqual(self.path.read_bytes(), before)
        for memory in (3, 4, 5):
            self.editor.mem_update(memory, content="Revised memory")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT id, kind FROM observations ORDER BY id").fetchall(),
                             [(1, "ambiguous"), (2, "ambiguous"), (3, "memory"), (4, "memory"), (5, "memory")])
        self.assertEqual({row["id"] for row in self.editor.mem_search("candidate")}, {1, 2})

    def test_noop_does_not_create_editor_or_version_and_inputs_are_validated(self):
        memory = self.original.mem_save("Fixture title", "Fixture content")
        before = self.path.read_bytes()
        for changes in ({}, {"title": " \t"}, {"content": ""}, {"content": 1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.editor.mem_update(memory, **changes)
            self.assertEqual(self.path.read_bytes(), before)
        for invalid_id in (True, 0, "1", 2**63):
            with self.assertRaises(ValueError):
                self.editor.mem_update(invalid_id, title="Valid")
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.editor.mem_update(memory, title="Fixture title", content="Fixture content"),
                         {"id": memory, "updated": False})
        self.assertEqual(self.path.read_bytes(), before)

    def test_after_update_failure_rolls_back_version_and_index(self):
        memory = self.original.mem_save("Before title", "Before text")

        def assert_rollback(diagnostic):
            before = self.path.read_bytes()
            with self.assertRaisesRegex(sqlite3.IntegrityError, diagnostic):
                self.editor.mem_update(memory, content="Uncommitted content")
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(self.editor.mem_search("Before text")[0]["id"], memory)
            self.assertEqual(self.editor.mem_search("Uncommitted"), [])

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TRIGGER reject_version AFTER INSERT ON observation_versions
                BEGIN SELECT RAISE(FAIL, 'version-stage'); END
            """)
        assert_rollback("version-stage")
        with closing(sqlite3.connect(self.path)) as db, db:
            fts_trigger = db.execute(
                "SELECT sql FROM sqlite_schema WHERE name = 'observations_fts_update'"
            ).fetchone()[0]
            db.executescript("""
                DROP TRIGGER reject_version;
                DROP TRIGGER observations_fts_update;
            """ + fts_trigger.removesuffix("END") + """
                SELECT CASE WHEN EXISTS (SELECT 1 FROM observations_fts
                    WHERE observations_fts MATCH 'Uncommitted' AND rowid = new.id)
                    AND NOT EXISTS (SELECT 1 FROM observations_fts
                    WHERE observations_fts MATCH 'Before text' AND rowid = new.id)
                    THEN RAISE(FAIL, 'fts-stage') ELSE RAISE(FAIL, 'fts-not-changed') END;
                END;
            """)
        assert_rollback("fts-stage")

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from menso import MemoryStore, SessionContext


_FIXTURES = Path(__file__).with_name("fixtures")


class MemSearchPromptsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-search-prompts-")
        self.addCleanup(scratch.cleanup)
        self.db_path = Path(scratch.name) / "memory.sqlite3"

    def writer(self, project="project", session="current"):
        return MemoryStore(self.db_path, SessionContext(project, session, capture_user_prompts=True))

    def reader(self, project="project"):
        return MemoryStore(self.db_path, SessionContext(project, "reader", allow_prompt_search=True))

    def test_capture_permission_does_not_allow_reading_or_open_database(self):
        writer = self.writer()
        with patch("menso.storage.sqlite3.connect") as unopened:
            with self.assertRaises(PermissionError):
                writer.mem_search_prompts("synthetic")
            unopened.assert_not_called()
        self.assertFalse(self.db_path.exists())

    def test_read_only_permission_filters_projects_in_both_paths_without_capturing(self):
        foreign = self.writer("project-other", "foreign")
        foreign.record_user_prompt("message-1", "Synthetic relámpago %_")
        own = self.writer("project", "own")
        own.mem_save("Legacy note", "Synthetic observation")
        prompt_id = own.record_user_prompt("message-1", "Synthetic relámpago %_")
        with closing(sqlite3.connect(self.db_path)) as db:
            (created_at,) = db.execute(
                "SELECT created_at FROM user_prompts WHERE id = ?", (prompt_id,)
            ).fetchone()
        reader = self.reader()
        before = self.db_path.read_bytes()
        expected = [{
            "id": prompt_id, "session_id": "own", "created_at": created_at,
            "preview": "Synthetic relámpago %_",
        }]

        self.assertIsNone(reader.record_user_prompt("not-captured", "Synthetic text"))
        for query in ("lamp", "%", "%_"):
            self.assertEqual(reader.mem_search_prompts(query), expected)
        self.assertEqual(reader.mem_search_prompts("missing"), [])
        self.assertEqual(reader.mem_search("lamp"), [])
        self.assertEqual([row["content"] for row in reader.mem_context()["observations"]],
                         ["Synthetic observation"])
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_quotes_and_or_are_matched_as_text(self):
        writer = self.writer()
        literal = '"blue" OR "green"'
        expected = writer.record_user_prompt("literal", literal)
        writer.record_user_prompt("decoy", "blue and green")

        self.assertEqual(
            [row["id"] for row in self.reader().mem_search_prompts(literal)], [expected]
        )

    def test_result_limit_and_preview_limit_use_characters(self):
        writer = self.writer()
        content = "needle " + "á" * 250
        ids = [writer.record_user_prompt(f"message-{i}", content) for i in range(12)]

        for query in ("needle", "á"):
            with self.subTest(query=query):
                rows = self.reader().mem_search_prompts(query)
                self.assertEqual([row["id"] for row in rows], ids[:10])
                self.assertEqual([row["preview"] for row in rows], [content[:200]] * 10)
                self.assertTrue(all(set(row) == {"id", "session_id", "created_at", "preview"} for row in rows))

    def test_relevance_precedes_id_and_id_breaks_ties(self):
        writer = self.writer()
        weak = writer.record_user_prompt("weak", "needle " + "unrelated" * 30)
        first = writer.record_user_prompt("first", "needle needle")
        second = writer.record_user_prompt("second", "needle needle")
        self.assertEqual(
            [row["id"] for row in self.reader().mem_search_prompts("needle")],
            [first, second, weak],
        )

    def test_empty_and_nul_queries_are_rejected_before_opening_database(self):
        reader = self.reader()
        with patch("menso.storage.sqlite3.connect") as unopened:
            for query in ("", " \t", "\0", "synthetic\0text"):
                with self.subTest(query=query), self.assertRaises(ValueError):
                    reader.mem_search_prompts(query)
            unopened.assert_not_called()
        self.assertFalse(self.db_path.exists())

    def test_legacy_database_without_index_is_not_upgraded_by_search(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            for name in ("schema_before_user_prompts.sql", "user_prompts_step_16.sql"):
                db.executescript((_FIXTURES / name).read_text(encoding="utf-8"))
            db.execute("INSERT INTO sessions (id, project) VALUES (?, ?)", ("current", "project"))
            db.execute(
                "INSERT INTO user_prompts (session_id, message_id, content) VALUES (?, ?, ?)",
                ("current", "message-1", "Synthetic text"),
            )
        before = self.db_path.read_bytes()
        for query in ("syn", "sy"):
            with self.subTest(query=query), self.assertRaisesRegex(RuntimeError, "Prompt search index"):
                self.reader().mem_search_prompts(query)
            self.assertEqual(self.db_path.read_bytes(), before)

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from menso import MemoryStore, SessionContext


class MemSearchTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-search-")
        self.addCleanup(scratch.cleanup)
        self.db_path = Path(scratch.name) / "memory.sqlite3"
        self.store = self.store_for("project", "current")

    def store_for(self, project, session):
        context = SessionContext.open_remote(project, conversation_id=session)
        return MemoryStore(self.db_path, context)

    def test_title_and_content_fragments_return_saved_fields_without_writing(self):
        observation_id = self.store.mem_save("Relámpago", "Telescopio")
        with closing(sqlite3.connect(self.db_path)) as db:
            (created_at,) = db.execute(
                "SELECT created_at FROM observations WHERE id = ?", (observation_id,)
            ).fetchone()
        before = self.db_path.read_bytes()
        expected = [{
            "id": observation_id,
            "title": "Relámpago",
            "content": "Telescopio",
            "created_at": created_at,
        }]

        self.assertEqual(self.store.mem_search("lamp"), expected)
        self.assertEqual(self.store.mem_search("lesco"), expected)
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_both_search_paths_include_other_sessions_but_not_other_projects(self):
        title, content = "shared %_ marker", "Same text"
        other_session = self.store_for("project", "other-session")
        other_project = self.store_for("project-other", "hidden")
        other_project.mem_save(title, content)
        visible_ids = [
            self.store.mem_save(title, content),
            other_session.mem_save(title, content),
        ]

        for query in ("shared", "%", "%_"):
            with self.subTest(query=query):
                self.assertEqual(
                    [result["id"] for result in self.store.mem_search(query)], visible_ids
                )

    def test_quotes_and_or_are_matched_as_literal_text(self):
        literal = '"blue" OR "green"'
        expected_id = self.store.mem_save("Expression", literal)
        self.store.mem_save("Decoy", "blue and green")

        self.assertEqual([row["id"] for row in self.store.mem_search(literal)], [expected_id])

    def test_short_queries_match_literal_title_and_content(self):
        expected_id = self.store.mem_save("100% done", "Use a_b")
        self.store.mem_save("100 done", "Use axb")

        for query in ("%", "a_"):
            with self.subTest(query=query):
                self.assertEqual([row["id"] for row in self.store.mem_search(query)], [expected_id])

    def test_empty_queries_are_rejected(self):
        for query in ("", " \t"):
            with self.subTest(query=query):
                with self.assertRaises(ValueError):
                    self.store.mem_search(query)

    def test_missing_matches_return_an_empty_list(self):
        self.assertEqual(self.store.mem_search("missing"), [])
        self.assertFalse(self.db_path.exists())
        self.store.mem_save("Title", "Content")
        self.assertEqual(self.store.mem_search("missing"), [])
        self.assertEqual(self.store.mem_search("%"), [])

    def test_relevance_precedes_id_and_id_breaks_ties(self):
        weak_id = self.store.mem_save("needle", "A long unrelated note about cooking and travel")
        first_id = self.store.mem_save("needle", "needle")
        second_id = self.store.mem_save("needle", "needle")

        self.assertEqual(
            [row["id"] for row in self.store.mem_search("needle")],
            [first_id, second_id, weak_id],
        )

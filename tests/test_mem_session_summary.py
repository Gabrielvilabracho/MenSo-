import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from menso import MemoryStore, SessionContext, SessionProjectMismatch


class MemSessionSummaryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-summary-")
        self.addCleanup(scratch.cleanup)
        self.db_path = Path(scratch.name) / "memory.sqlite3"
        self.store = self.store_for("project", "current")

    def store_for(self, project, session):
        return MemoryStore(self.db_path, SessionContext(project, session))

    def test_summary_survives_reopen_and_session_stays_open(self):
        content = "  We verified the telescope.  "
        summary_id = self.store.mem_session_summary(content)

        reopened = self.store_for("project", "current")
        context = reopened.mem_context()
        self.assertEqual(len(context["sessions"]), 1)
        self.assertEqual(context["sessions"][0]["id"], "current")
        self.assertEqual(context["sessions"][0]["summary"], content)
        observation = context["observations"][0]
        self.assertEqual(observation["session_id"], "current")
        self.assertEqual(reopened.mem_search("lesco"), [{
            "id": summary_id,
            "title": "Session summary: project",
            "content": content,
            "created_at": observation["created_at"],
        }])
        note_id = reopened.mem_save("Continued", "Same session")
        context = reopened.mem_context()
        self.assertEqual(len(context["sessions"]), 1)
        self.assertEqual(context["sessions"][0]["summary"], content)
        self.assertEqual(
            {(row["id"], row["session_id"]) for row in context["observations"]},
            {(summary_id, "current"), (note_id, "current")},
        )

    def test_later_summary_replaces_context_summary_but_not_search_history(self):
        first = self.store.mem_session_summary("Reviewed the telescope")
        last = self.store.mem_session_summary("Calibrated the microscope")

        context = self.store.mem_context()
        self.assertEqual(context["sessions"][0]["summary"], "Calibrated the microscope")
        self.assertEqual([row["id"] for row in self.store.mem_search("telescope")], [first])
        self.assertEqual([row["id"] for row in self.store.mem_search("microscope")], [last])
        self.assertEqual({row["id"] for row in context["observations"]}, {first, last})

    def test_identical_summaries_do_not_share_an_observation_across_sessions(self):
        content = "Documented the parser"
        first = self.store.mem_session_summary(content)
        second = self.store_for("project", "other").mem_session_summary(content)

        context = self.store.mem_context()
        self.assertNotEqual(first, second)
        self.assertEqual(
            {(row["id"], row["session_id"], row["content"]) for row in context["observations"]},
            {(first, "current", content), (second, "other", content)},
        )

    def test_blank_summary_does_not_create_or_modify_database(self):
        for content in ("", " \t\n"):
            with self.subTest(content=content):
                with self.assertRaises(ValueError):
                    self.store.mem_session_summary(content)
                self.assertFalse(self.db_path.exists())
        self.store.mem_save("Existing", "Keep this")
        before = self.db_path.read_bytes()
        with self.assertRaises(ValueError):
            self.store.mem_session_summary(" ")
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_session_owned_by_another_project_is_rejected_without_changes(self):
        self.store_for("other-project", "current").mem_save("Existing", "Keep this")
        before = self.db_path.read_bytes()

        with self.assertRaises(SessionProjectMismatch):
            self.store.mem_session_summary("Denied")

        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(self.store.mem_context(), {"sessions": [], "observations": []})

    def test_failed_summary_update_rolls_back_observation_and_new_session(self):
        self.store.mem_save("Existing", "Keep this")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("""
                CREATE TRIGGER reject_summary BEFORE UPDATE OF summary ON sessions
                BEGIN
                    SELECT RAISE(ABORT, 'forced summary update failure');
                END
            """)
        before = self.db_path.read_bytes()

        for session in ("current", "not-yet-created"):
            with self.subTest(session=session):
                store = self.store_for("project", session)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "forced summary update failure"):
                    store.mem_session_summary("Uncommitted summary")
                self.assertEqual(self.db_path.read_bytes(), before)
                self.assertEqual(store.mem_search("Uncommitted"), [])

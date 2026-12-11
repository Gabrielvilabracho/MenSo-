import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from menso import MemoryStore, SessionContext


class MemContextTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-context-")
        self.addCleanup(scratch.cleanup)
        self.db_path = Path(scratch.name) / "memory #1?.sqlite3"
        self.store = self.store_for("project", "current")

    def store_for(self, project, session):
        return MemoryStore(self.db_path, SessionContext(project, session))

    def test_orders_and_limits_both_lists_independently(self):
        sessions = [
            ("s1", "2026-01-02 00:00:00"),
            ("s2", "2026-01-03 00:00:00"),
            ("s3", "2026-01-03 00:00:00"),
            ("s4", "2026-01-04 00:00:00"),
            ("s5", "2026-01-05 00:00:00"),
            ("s6", "2026-01-01 00:00:00"),
        ]
        observations = []
        for index in range(12):
            session = sessions[index % len(sessions)][0]
            title = f"Title {index}"
            observation_id = self.store_for("project", session).mem_save(title, "Content")
            day = 7 if index == 5 else index % 4 + 1
            observations.append({
                "id": observation_id,
                "session_id": session,
                "title": title,
                "content": "Content",
                "created_at": f"2026-02-{day:02d} 00:00:00",
            })
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executemany("UPDATE sessions SET started_at = ? WHERE id = ?", [
                (date, session) for session, date in sessions
            ])
            db.executemany("UPDATE observations SET created_at = ? WHERE id = ?", [
                (row["created_at"], row["id"]) for row in observations
            ])
        expected = {
            "sessions": [
                {"id": sessions[index][0], "started_at": sessions[index][1], "summary": None}
                for index in (4, 3, 2, 1, 0)
            ],
            "observations": [
                observations[index] for index in (5, 11, 7, 3, 10, 6, 2, 9, 1, 8)
            ],
        }

        self.assertEqual(self.store.mem_context(), expected)

    def test_reads_saved_and_missing_summaries_without_writing(self):
        self.store_for("project", "with-summary").mem_save("Title", "Content")
        self.store_for("project", "without-summary").mem_save("Title", "Content")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE sessions SET summary = ? WHERE id = ?", ("Saved", "with-summary"))
        before = self.db_path.read_bytes()

        summaries = {row["id"]: row["summary"] for row in self.store.mem_context()["sessions"]}

        self.assertEqual(summaries, {"with-summary": "Saved", "without-summary": None})
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_neither_list_includes_other_projects(self):
        own = self.store_for("project", "visible").mem_save("Same title", "Same content")
        self.store_for("project-other", "hidden").mem_save("Same title", "Same content")

        result = self.store.mem_context()

        self.assertEqual([row["id"] for row in result["sessions"]], ["visible"])
        self.assertEqual([row["id"] for row in result["observations"]], [own])

    def test_empty_context_does_not_create_database(self):
        expected = {"sessions": [], "observations": []}
        self.assertEqual(self.store.mem_context(), expected)
        self.assertFalse(self.db_path.exists())
        self.store_for("project-other", "hidden").mem_save("Title", "Content")
        self.assertEqual(self.store.mem_context(), expected)

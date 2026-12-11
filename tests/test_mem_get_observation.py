import sqlite3
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from menso import MemoryStore, SessionContext


class MemGetObservationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-detail-")
        self.addCleanup(scratch.cleanup)
        self.db_path = Path(scratch.name) / "memory #1?.sqlite3"
        self.reader = self.store_for("project", "unregistered-reader")

    def store_for(self, project, session):
        return MemoryStore(self.db_path, SessionContext(project, session))

    def test_returns_current_full_memory_from_another_session_without_writing(self):
        writer = self.store_for("project", "writer")
        observation_id = writer.mem_save("Old title", "Old content")
        with closing(sqlite3.connect(self.db_path)) as db:
            (created_at,) = db.execute(
                "SELECT created_at FROM observations WHERE id = ?", (observation_id,)
            ).fetchone()
        content = "First line\n" + "Contenido completo. " * 100 + "\nLast line."
        writer.mem_update(observation_id, title="Current title", content=content)
        before = self.db_path.read_bytes()

        self.assertEqual(self.reader.mem_get_observation(observation_id), {
            "id": observation_id,
            "title": "Current title",
            "content": content,
            "created_at": created_at,
        })
        self.assertEqual(self.db_path.read_bytes(), before)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT id FROM sessions").fetchall(), [("writer",)])

    def test_foreign_project_and_unknown_ids_both_return_not_found(self):
        foreign_id = self.store_for("project-other", "writer").mem_save("Private", "Other project")
        before = self.db_path.read_bytes()

        self.assertIsNone(self.reader.mem_get_observation(foreign_id))
        self.assertIsNone(self.reader.mem_get_observation(foreign_id + 1))
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_missing_database_returns_not_found_without_creating_files(self):
        self.assertIsNone(self.reader.mem_get_observation(1))
        self.assertEqual(list(self.db_path.parent.iterdir()), [])

    def test_checkpointed_wal_detail_does_not_create_sidecars(self):
        own_id = self.store_for("project", "owner").mem_save("Visible title", "Visible content")
        foreign_id = self.store_for("other", "foreign").mem_save("Private", "Hidden")
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            (created_at,) = db.execute(
                "SELECT created_at FROM observations WHERE id = ?", (own_id,)
            ).fetchone()

        def files():
            return {
                path.name: sha256(path.read_bytes()).hexdigest()
                for path in self.db_path.parent.iterdir()
            }

        before = files()
        self.assertEqual(set(before), {self.db_path.name})
        for lookup_id, expected in (
            (foreign_id, None),
            (foreign_id + 1, None),
            (own_id, {
                "id": own_id,
                "title": "Visible title",
                "content": "Visible content",
                "created_at": created_at,
            }),
        ):
            with self.subTest(id=lookup_id):
                self.assertEqual(self.reader.mem_get_observation(lookup_id), expected)
                self.assertEqual(files(), before)

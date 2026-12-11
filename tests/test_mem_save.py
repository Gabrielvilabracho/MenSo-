import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from menso import MemoryStore, ProjectResolutionError, SessionContext, SessionProjectMismatch


class MemSaveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.db_path = self.root / "memory.sqlite3"

    def init_repo(self):
        repo = self.root / "example-repo"
        subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
        subdir = repo / "nested" / "workspace"
        subdir.mkdir(parents=True)
        return repo, subdir

    def write_config(self, root, text):
        config = root / ".menso" / "config.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(text, encoding="utf-8")

    def connect(self):
        return closing(sqlite3.connect(self.db_path))

    def snapshot(self):
        with self.connect() as db:
            return (
                db.execute("SELECT id, project FROM sessions ORDER BY id").fetchall(),
                db.execute(
                    "SELECT id, session_id, title, content FROM observations ORDER BY id"
                ).fetchall(),
            )

    def test_config_takes_priority_over_git_from_a_subdirectory(self):
        repo, subdir = self.init_repo()
        self.write_config(repo, json.dumps({"project": "configured-project"}))
        context = SessionContext.open_local(subdir, conversation_id="conversation")

        MemoryStore(self.db_path, context).mem_save("Title", "Content")

        self.assertEqual(self.snapshot()[0], [("conversation", "configured-project")])

    def test_git_fallback_uses_repository_root_from_a_subdirectory(self):
        repo, subdir = self.init_repo()
        context = SessionContext.open_local(subdir, conversation_id="conversation")

        MemoryStore(self.db_path, context).mem_save("Title", "Content")

        self.assertEqual(self.snapshot()[0], [("conversation", repo.name)])

    def test_invalid_config_rejects_save_without_falling_back_to_git(self):
        repo, subdir = self.init_repo()
        for invalid in ("{", "[]", "{}", '{"project": 3}', '{"project": "  "}'):
            with self.subTest(config=invalid):
                self.write_config(repo, invalid)
                with self.assertRaises(ProjectResolutionError):
                    context = SessionContext.open_local(subdir)
                    MemoryStore(self.db_path, context).mem_save("Title", "Content")
                self.assertFalse(self.db_path.exists())

    def test_unknown_project_does_not_create_database(self):
        with self.assertRaises(ProjectResolutionError):
            context = SessionContext.open_local(self.root)
            MemoryStore(self.db_path, context).mem_save("Title", "Content")
        self.assertFalse(self.db_path.exists())

    def test_generated_id_is_reused_and_memories_survive_reopening(self):
        self.write_config(self.root, json.dumps({"project": "local"}))
        context = SessionContext.open_local(self.root)
        first_id = MemoryStore(self.db_path, context).mem_save("First", "It's saved")
        second_id = MemoryStore(self.db_path, context).mem_save("Second", "Other content")

        self.assertIsInstance(first_id, int)
        self.assertIsInstance(second_id, int)
        self.assertNotEqual(first_id, second_id)
        self.assertTrue(context.session_id)
        self.assertNotEqual(context.session_id, SessionContext.open_local(self.root).session_id)
        self.assertEqual(
            self.snapshot(),
            (
                [(context.session_id, "local")],
                [
                    (first_id, context.session_id, "First", "It's saved"),
                    (second_id, context.session_id, "Second", "Other content"),
                ],
            ),
        )

    def test_remote_context_uses_supplied_project_and_conversation_id(self):
        context = SessionContext.open_remote("remote-project", conversation_id="remote-id")

        observation_id = MemoryStore(self.db_path, context).mem_save("Title", "Content")

        self.assertEqual(
            self.snapshot(),
            ([("remote-id", "remote-project")], [(observation_id, "remote-id", "Title", "Content")]),
        )

    def test_session_owned_by_another_project_is_rejected_without_changes(self):
        owner = SessionContext.open_remote("owner", conversation_id="shared-id")
        other = SessionContext.open_remote("other", conversation_id="shared-id")
        MemoryStore(self.db_path, owner).mem_save("Existing", "Keep this")
        before = self.snapshot()

        with self.assertRaises(SessionProjectMismatch):
            MemoryStore(self.db_path, other).mem_save("Denied", "Do not save")

        self.assertEqual(self.snapshot(), before)

    def test_failed_observation_insert_rolls_back_new_session(self):
        existing = SessionContext.open_remote("owner", conversation_id="existing")
        fresh = SessionContext.open_remote("owner", conversation_id="fresh")
        MemoryStore(self.db_path, existing).mem_save("Existing", "Keep this")
        with self.connect() as db:
            db.execute("""
                CREATE TRIGGER reject_observation BEFORE INSERT ON observations
                BEGIN
                    SELECT RAISE(ABORT, 'forced insert failure');
                END
            """)
        before = self.snapshot()

        with self.assertRaisesRegex(sqlite3.IntegrityError, "forced insert failure"):
            MemoryStore(self.db_path, fresh).mem_save("Rejected", "Do not save")

        self.assertEqual(self.snapshot(), before)

    def test_blank_title_or_content_does_not_create_database(self):
        store = MemoryStore(self.db_path, SessionContext.open_remote("project"))
        for title, content in (("", "Content"), (" \t", "Content"), ("Title", ""), ("Title", "\n")):
            with self.subTest(title=title, content=content):
                with self.assertRaises(ValueError):
                    store.mem_save(title, content)
                self.assertFalse(self.db_path.exists())

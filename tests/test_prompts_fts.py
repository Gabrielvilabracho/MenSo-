import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from menso import MemoryStore, SessionContext


_FIXTURES = Path(__file__).with_name("fixtures")


class PromptsFtsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-prompts-fts-")
        self.addCleanup(scratch.cleanup)
        self.db_path = Path(scratch.name) / "memory.sqlite3"
        self.store = MemoryStore(
            self.db_path, SessionContext("project", "current", capture_user_prompts=True)
        )

    def create_step_16_database(self):
        schema = "\n".join(
            (_FIXTURES / name).read_text(encoding="utf-8")
            for name in ("schema_before_user_prompts.sql", "user_prompts_step_16.sql")
        )
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript(schema)
            db.execute(
                "INSERT INTO sessions (id, project, summary) VALUES (?, ?, ?)",
                ("current", "project", "Legacy checkpoint"),
            )
            db.execute(
                "INSERT INTO observations (session_id, title, content) VALUES (?, ?, ?)",
                ("current", "Legacy memory", "Synthetic old note"),
            )
            db.execute(
                "INSERT INTO user_prompts (id, session_id, message_id, content) VALUES (?, ?, ?, ?)",
                (17, "current", "legacy-message", "Synthetic brújula"),
            )
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name = ?", ("prompts_fts",)
            ).fetchone())

    def match(self, query):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(
                "SELECT rowid, content FROM prompts_fts WHERE prompts_fts MATCH ? ORDER BY rowid",
                (query,),
            ).fetchall()

    def test_new_prompt_matches_an_unaccented_fragment_but_not_in_memory_apis(self):
        self.store.mem_save("Telescope", "Synthetic note")
        context_before = self.store.mem_context()
        memories_before = self.store.mem_search("lesco")

        prompt = self.store.record_user_prompt("message-1", "Synthetic relámpago")

        self.assertEqual(self.match("lamp"), [(prompt, "Synthetic relámpago")])
        self.assertEqual(self.match("message"), [])
        self.assertEqual(self.store.mem_context(), context_before)
        self.assertEqual(self.store.mem_search("lesco"), memories_before)
        self.assertEqual(self.store.mem_search("lamp"), [])

    def test_step_16_messages_are_backfilled_exactly_once_on_write(self):
        self.create_step_16_database()
        context_before = self.store.mem_context()
        memories_before = self.store.mem_search("legacy")
        initial_bytes = self.db_path.read_bytes()
        disabled = MemoryStore(self.db_path, SessionContext("project", "current"))
        with patch("menso.storage.sqlite3.connect") as unopened:
            self.assertIsNone(disabled.record_user_prompt("legacy-message", "Synthetic brújula"))
            unopened.assert_not_called()
        self.assertEqual(self.db_path.read_bytes(), initial_bytes)

        statements = []
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch("menso.storage.sqlite3.connect", side_effect=traced_connect):
            self.assertEqual(self.store.record_user_prompt("legacy-message", "Synthetic brújula"), 17)
            self.assertEqual(self.store.record_user_prompt("legacy-message", "Synthetic brújula"), 17)
        rebuilds = [
            sql for sql in statements
            if sql.strip().lower().startswith("insert into prompts_fts") and "'rebuild'" in sql.lower()
        ]
        self.assertEqual(len(rebuilds), 1)
        self.assertEqual(self.match("ruju"), [(17, "Synthetic brújula")])
        self.assertEqual(self.store.mem_context(), context_before)
        self.assertEqual(self.store.mem_search("legacy"), memories_before)

    def test_sqlite_update_and_delete_remove_old_matches(self):
        prompt = self.store.record_user_prompt("message-1", "Synthetic brújula")
        self.assertEqual(self.match("ruju"), [(prompt, "Synthetic brújula")])

        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE user_prompts SET content = ? WHERE id = ?", ("Synthetic montaña", prompt))
        self.assertEqual(self.match("ruju"), [])
        self.assertEqual(self.match("ontan"), [(prompt, "Synthetic montaña")])

        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("DELETE FROM user_prompts WHERE id = ?", (prompt,))
        self.assertEqual(self.match("ontan"), [])

    def test_failed_upgrade_rolls_back_index_and_can_be_retried(self):
        self.create_step_16_database()
        before = self.db_path.read_bytes()
        connect = sqlite3.connect

        class FailAfterRebuild(sqlite3.Connection):
            def execute(self, sql, parameters=(), /):
                result = super().execute(sql, parameters)
                if sql.strip().lower().startswith("insert into prompts_fts") and "'rebuild'" in sql.lower():
                    raise sqlite3.OperationalError("forced backfill failure")
                return result

        def failing_connect(*args, **kwargs):
            return connect(*args, factory=FailAfterRebuild, **kwargs)

        with patch("menso.storage.sqlite3.connect", side_effect=failing_connect):
            with self.assertRaisesRegex(sqlite3.OperationalError, "forced backfill failure"):
                self.store.mem_save("Rejected note", "Synthetic text")
        self.assertEqual(self.db_path.read_bytes(), before)

        self.store.mem_save("New note", "Synthetic text")
        self.assertEqual(self.match("ruju"), [(17, "Synthetic brújula")])

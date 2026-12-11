import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from menso import MemoryStore, SessionContext, SessionProjectMismatch
from menso.storage import SQLiteStorage


_SCHEMA = Path(__file__).resolve().parents[1] / "schema.sql"


class MemSessionEndTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-session-end-")
        self.addCleanup(scratch.cleanup)
        self.db_path = Path(scratch.name) / "memory.sqlite3"
        self.store = MemoryStore(self.db_path, SessionContext(
            "project", "chat", capture_user_prompts=True, allow_prompt_search=True,
        ))

    def legacy_database(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript("""
                CREATE TABLE sessions (
                    id TEXT NOT NULL PRIMARY KEY, project TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, summary TEXT
                );
            """ + _SCHEMA.read_text(encoding="utf-8"))
            db.execute("INSERT INTO sessions VALUES ('legacy', 'project', '2000-01-01', 'Legacy summary')")
            db.execute("INSERT INTO observations (session_id, title, content) VALUES ('legacy', 'Legacy', 'Memory')")
            db.execute("INSERT INTO user_prompts (session_id, message_id, content) VALUES ('legacy', '01', 'Legacy prompt')")
            db.execute("INSERT INTO menso_schema_migrations VALUES ('prompts_fts_backfill')")
        # This fixture is legacy only with respect to the sessions.ended_at column.
        SQLiteStorage(self.db_path).migrate_observation_uuids()

    def test_existing_database_migrates_once_without_closing_or_losing_rows(self):
        self.legacy_database()
        before = self.db_path.read_bytes()
        self.assertEqual(self.store.mem_context()["sessions"],
                         [{"id": "legacy", "started_at": "2000-01-01", "summary": "Legacy summary"}])
        self.assertEqual(self.db_path.read_bytes(), before)
        with closing(sqlite3.connect(self.db_path)) as db:
            schema_before = db.execute("SELECT * FROM sqlite_schema WHERE name != 'sessions'").fetchall()
        statements = []
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch("menso.storage.sqlite3.connect", side_effect=traced_connect):
            self.store.mem_session_summary("New summary")
            self.store.mem_save("Still open", "New memory")
        self.assertEqual(sum("ALTER TABLE sessions ADD COLUMN ended_at" in sql for sql in statements), 1)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT id, summary, ended_at FROM sessions ORDER BY id").fetchall(),
                             [("chat", "New summary", None), ("legacy", "Legacy summary", None)])
            self.assertEqual(db.execute("SELECT * FROM sqlite_schema WHERE name != 'sessions'").fetchall(),
                             schema_before)
        self.assertEqual(self.store.mem_search("legacy")[0]["content"], "Memory")
        self.assertEqual(self.store.mem_search_prompts("legacy")[0]["preview"], "Legacy prompt")

    def test_explicit_close_is_idempotent_readable_and_rejects_all_writes(self):
        self.store.record_user_prompt("01", "Synthetic prompt")
        summary_id = self.store.mem_session_summary("Synthetic summary")
        observation_id = self.store.mem_save("Synthetic note", "Synthetic memory")
        before_close = self.store.mem_context()
        result = self.store.mem_session_end()
        self.assertEqual(result["session_id"], "chat")
        datetime.fromisoformat(result["ended_at"])
        before_retries = self.db_path.read_bytes()
        statements = []
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch("menso.storage.sqlite3.connect", side_effect=traced_connect):
            self.assertEqual(self.store.mem_session_end(), result)
        self.assertFalse(any(sql.lstrip().startswith("UPDATE") for sql in statements))
        self.assertEqual(self.db_path.read_bytes(), before_retries)
        for write, arguments in (
            (self.store.mem_save, ("Rejected", "Rejected")),
            (self.store.mem_session_summary, ("Rejected",)),
            (self.store.record_user_prompt, ("02", "Rejected")),
        ):
            with self.assertRaisesRegex(RuntimeError, "closed"):
                write(*arguments)
            self.assertEqual(self.db_path.read_bytes(), before_retries)
        self.assertEqual(self.store.mem_context(), before_close)
        self.assertEqual({row["id"] for row in self.store.mem_search("Synthetic")}, {summary_id, observation_id})
        self.assertEqual(self.store.mem_search_prompts("Synthetic")[0]["preview"], "Synthetic prompt")
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT ended_at, summary FROM sessions").fetchone(),
                             (result["ended_at"], "Synthetic summary"))

    def test_unknown_and_foreign_session_cannot_close_or_migrate(self):
        with self.assertRaises(SessionProjectMismatch):
            self.store.mem_session_end()
        self.assertFalse(self.db_path.exists())
        self.legacy_database()
        before = self.db_path.read_bytes()
        for store in (self.store, MemoryStore(self.db_path, SessionContext("other", "legacy"))):
            with self.assertRaises(SessionProjectMismatch):
                store.mem_session_end()
            self.assertEqual(self.db_path.read_bytes(), before)
        legacy = self.store.for_session("legacy")
        self.assertEqual(legacy.mem_session_end()["session_id"], "legacy")
        self.assertEqual(legacy.mem_context()["sessions"][0]["summary"], "Legacy summary")

    def test_writer_waiting_behind_close_is_rejected(self):
        self.store.mem_save("Before", "Kept")
        close_has_lock = threading.Event()
        writer_attempts_begin = threading.Event()
        allow_commit = threading.Event()
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            closer = threading.current_thread().name.startswith("close-session")

            def trace(sql):
                if closer and sql.lstrip().startswith("UPDATE sessions"):
                    close_has_lock.set()
                    allow_commit.wait(8)
                elif not closer and sql.lstrip().startswith("BEGIN IMMEDIATE"):
                    writer_attempts_begin.set()

            db.set_trace_callback(trace)
            return db

        with (patch("menso.storage.sqlite3.connect", side_effect=traced_connect),
              ThreadPoolExecutor(1, thread_name_prefix="close-session") as closer,
              ThreadPoolExecutor(1, thread_name_prefix="write-session") as writer):
            close = closer.submit(self.store.mem_session_end)
            try:
                self.assertTrue(close_has_lock.wait(5))
                write = writer.submit(self.store.mem_save, "Too late", "Rejected")
                self.assertTrue(writer_attempts_begin.wait(5))
                self.assertFalse(write.done())
            finally:
                allow_commit.set()
            result = close.result(timeout=8)
            with self.assertRaisesRegex(RuntimeError, "closed"):
                write.result(timeout=8)
        self.assertEqual(self.store.mem_session_end(), result)
        self.assertEqual([row["content"] for row in self.store.mem_context()["observations"]], ["Kept"])

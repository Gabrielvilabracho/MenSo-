import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from menso import MemoryStore, SessionContext, SessionProjectMismatch


_LEGACY_SCHEMA = Path(__file__).with_name("fixtures") / "schema_before_user_prompts.sql"


class UserPromptTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-prompts-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.db_path = self.root / "memory.sqlite3"

    def enabled_store(self, project="project", session="current"):
        context = SessionContext(project, session, capture_user_prompts=True)
        return MemoryStore(self.db_path, context)

    def rows(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(
                "SELECT id, session_id, message_id, content FROM user_prompts ORDER BY id"
            ).fetchall()

    def test_disabled_capture_skips_without_opening_database(self):
        store = MemoryStore(self.db_path, SessionContext("project", "current"))
        with patch("menso.storage.sqlite3.connect") as connect:
            self.assertIsNone(store.record_user_prompt("message-1", "Synthetic text"))
            connect.assert_not_called()
        self.assertFalse(self.db_path.exists())
        store.mem_save("Existing observation", "Synthetic note")
        before = self.db_path.read_bytes()
        with patch("menso.storage.sqlite3.connect") as connect:
            self.assertIsNone(store.record_user_prompt("message-1", "Synthetic text"))
            connect.assert_not_called()
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_repository_configuration_cannot_enable_capture(self):
        config = self.root / ".menso"
        config.mkdir()
        (config / "config.json").write_text(
            '{"project": "configured", "capture_user_prompts": true}', encoding="utf-8"
        )
        configured = SessionContext.open_local(self.root, conversation_id="current")
        store = MemoryStore(self.db_path, configured)
        self.assertIsNone(store.record_user_prompt("message-1", "Synthetic text"))
        self.assertFalse(self.db_path.exists())
        opted_in = SessionContext.open_local(
            self.root, conversation_id="current", capture_user_prompts=True
        )
        saved = MemoryStore(self.db_path, opted_in).record_user_prompt("message-1", "Synthetic text")
        self.assertEqual(self.rows(), [(saved, "current", "message-1", "Synthetic text")])

    def test_capture_requires_boolean_opt_in(self):
        with self.assertRaises(ValueError):
            SessionContext("project", "current", capture_user_prompts="false")
        self.assertFalse(self.db_path.exists())

    def test_enabled_capture_stores_exact_text_and_stays_out_of_memory_reads(self):
        store = self.enabled_store()
        content = "  Synthetic message with accents: brújula.\n"
        row_id = store.record_user_prompt("message-1", content)

        self.assertIsInstance(row_id, int)
        self.assertEqual(self.rows(), [(row_id, "current", "message-1", content)])
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertTrue(db.execute("SELECT created_at FROM user_prompts").fetchone()[0])
            self.assertEqual(db.execute("SELECT project FROM sessions").fetchall(), [("project",)])
        self.assertEqual(store.mem_context()["observations"], [])
        self.assertEqual(store.mem_search("brújula"), [])

    def test_enabled_capture_rejects_blank_inputs_before_opening_database(self):
        store = self.enabled_store()
        for message_id, content in (("", "Synthetic text"), (" \t", "Synthetic text"),
                                    ("message-1", ""), ("message-1", " \n")):
            with self.subTest(message_id=message_id, content=content):
                with self.assertRaises(ValueError):
                    store.record_user_prompt(message_id, content)
                self.assertFalse(self.db_path.exists())

    def test_retries_reuse_id_but_different_message_ids_can_share_text(self):
        store = self.enabled_store()
        content = "Same synthetic text"
        first = store.record_user_prompt("message-1", content)
        before = self.db_path.read_bytes()
        self.assertEqual(self.enabled_store().record_user_prompt("message-1", content), first)
        self.assertEqual(self.db_path.read_bytes(), before)
        second = store.record_user_prompt("message-2", content)
        self.assertNotEqual(second, first)
        self.assertEqual(self.rows(), [
            (first, "current", "message-1", content),
            (second, "current", "message-2", content),
        ])

    def test_conflict_does_not_overwrite_or_expose_content(self):
        store = self.enabled_store()
        original, changed = "Synthetic original", "Synthetic replacement"
        row_id = store.record_user_prompt("message-1", original)
        before = self.db_path.read_bytes()

        with self.assertRaises(ValueError) as error:
            store.record_user_prompt("message-1", changed)

        self.assertNotIn(original, str(error.exception))
        self.assertNotIn(changed, str(error.exception))
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(self.rows(), [(row_id, "current", "message-1", original)])

    def test_message_ids_are_session_scoped_and_cross_project_session_is_rejected(self):
        alpha = self.enabled_store("alpha", "alpha-session")
        beta = self.enabled_store("beta", "beta-session")
        alpha_id = alpha.record_user_prompt("message-1", "Synthetic alpha")
        beta_id = beta.record_user_prompt("message-1", "Synthetic beta")
        before = self.db_path.read_bytes()

        with self.assertRaises(SessionProjectMismatch):
            self.enabled_store("beta", "alpha-session").record_user_prompt("message-1", "Synthetic alpha")

        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(self.rows(), [
            (alpha_id, "alpha-session", "message-1", "Synthetic alpha"),
            (beta_id, "beta-session", "message-1", "Synthetic beta"),
        ])

    def test_legacy_database_upgrades_without_changing_existing_memory(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript(_LEGACY_SCHEMA.read_text(encoding="utf-8"))
            db.execute(
                "INSERT INTO sessions (id, project, summary) VALUES (?, ?, ?)",
                ("current", "project", "Legacy summary"),
            )
            db.execute(
                "INSERT INTO observations (id, session_id, title, content) VALUES (?, ?, ?, ?)",
                (17, "current", "Legacy observation", "Synthetic legacy text"),
            )
            self.assertIsNone(db.execute(
                "SELECT name FROM sqlite_master WHERE name = ?", ("user_prompts",)
            ).fetchone())
        store = self.enabled_store()
        context_before = store.mem_context()
        matches_before = store.mem_search("legacy")

        row_id = store.record_user_prompt("message-1", "Synthetic text")

        self.assertEqual(self.rows(), [(row_id, "current", "message-1", "Synthetic text")])
        self.assertEqual(store.mem_context(), context_before)
        self.assertEqual(store.mem_search("legacy"), matches_before)

    def test_capture_only_session_does_not_displace_context_and_can_be_promoted(self):
        for index in range(5):
            self.enabled_store(session=f"session-{index}").mem_session_summary(f"Summary {index}")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE sessions SET started_at = ?", ("2020-01-01 00:00:00",))
        store = self.enabled_store(session="prompt-only")
        before = store.mem_context()
        self.assertEqual(len(before["sessions"]), 5)

        store.record_user_prompt("message-1", "Synthetic text")
        self.assertEqual(store.mem_context(), before)

        for method in ("mem_save", "mem_session_summary"):
            with self.subTest(method=method):
                session = f"promote-{method}"
                promoted = self.enabled_store(session=session)
                promoted.record_user_prompt("message-1", "Synthetic text")
                self.assertNotIn(session, {row["id"] for row in promoted.mem_context()["sessions"]})
                args = ("Synthetic title", "Synthetic note") if method == "mem_save" else ("Synthetic summary",)
                observation_id = getattr(promoted, method)(*args)
                context = promoted.mem_context()
                self.assertIn(session, {row["id"] for row in context["sessions"]})
                self.assertIn(observation_id, {row["id"] for row in context["observations"]})

    def test_capture_in_legacy_empty_session_does_not_hide_it_from_context(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript(_LEGACY_SCHEMA.read_text(encoding="utf-8"))
            db.execute("INSERT INTO sessions (id, project) VALUES (?, ?)", ("current", "project"))
        store = self.enabled_store()
        before = store.mem_context()
        self.assertEqual([row["id"] for row in before["sessions"]], ["current"])

        store.record_user_prompt("message-1", "Synthetic text")

        self.assertEqual(store.mem_context(), before)

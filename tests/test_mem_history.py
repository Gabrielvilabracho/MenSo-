import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from menso import MemoryStore, SessionContext


_LEGACY_SCHEMA = Path(__file__).parent / "fixtures" / "schema_before_user_prompts.sql"
_EMPTY = {"versions": []}


class MemHistoryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-history-")
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "memory.sqlite3"

    def store(self, project="owner", session="reader", **permissions):
        return MemoryStore(self.path, SessionContext(project, session, **permissions))

    def test_paginates_exact_prior_text_of_a_closed_session_without_writes(self):
        original = self.store(session="original")
        editor = self.store(session="editor")
        reader = self.store(allow_memory_history=True)
        titles = [f"  Título {i}  " for i in range(13)]
        bodies = [f"\tFicción {i}\nlínea final  " for i in range(13)]
        memory = original.mem_save(titles[0], bodies[0])
        other = original.mem_save("Other", "Keep out of the selected history")
        original.mem_session_end()
        for i in range(1, 13):
            editor.mem_update(memory, title=titles[i], content=bodies[i])
            editor.mem_update(other, content=f"Synthetic other {i}")
        with closing(sqlite3.connect(self.path)) as db:
            versions = db.execute("""
                SELECT id, edited_at FROM observation_versions WHERE observation_id = ? ORDER BY id
            """, (memory,)).fetchall()
        expected = [
            {"version_id": version_id, "title": titles[i], "content": bodies[i], "edited_at": edited_at}
            for i, (version_id, edited_at) in reversed(list(enumerate(versions)))
        ]
        before = self.path.read_bytes()
        names = {path.name for path in self.path.parent.iterdir()}
        page1 = reader.mem_history(memory)
        page2 = reader.mem_history(memory, before_version_id=page1["next_before_version_id"])
        page3 = reader.mem_history(memory, before_version_id=page2["next_before_version_id"])
        self.assertEqual(page1, {"versions": expected[:5], "next_before_version_id": expected[4]["version_id"]})
        self.assertEqual(page2, {"versions": expected[5:10], "next_before_version_id": expected[9]["version_id"]})
        self.assertEqual(page3, {"versions": expected[10:]})
        self.assertEqual(reader.mem_history(memory, before_version_id=expected[-1]["version_id"]), _EMPTY)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual({path.name for path in self.path.parent.iterdir()}, names)
        self.assertEqual(reader.mem_search("Ficción 12")[0]["id"], memory)
        self.assertEqual(reader.mem_search("Ficción 11"), [])

    def test_same_empty_result_for_missing_foreign_and_unversioned_ids(self):
        reader = self.store(allow_memory_history=True)
        local_id = reader.mem_save("Local", "Synthetic")
        foreign = self.store(project="foreign", session="foreign")
        foreign_id = foreign.mem_save("Foreign", "Private prior version")
        foreign.mem_update(foreign_id, content="Replacement")
        before = self.path.read_bytes()
        for observation_id in (local_id, foreign_id, 999):
            self.assertEqual(reader.mem_history(observation_id), _EMPTY)
            self.assertEqual(reader.mem_history(observation_id, before_version_id=2**63 - 1), _EMPTY)
        self.assertEqual(self.path.read_bytes(), before)

    def test_denial_and_invalid_ids_do_not_open_sqlite(self):
        denied = self.store(capture_user_prompts=True, allow_prompt_search=True)
        allowed = self.store(allow_memory_history=True)
        with patch("menso.storage.sqlite3.connect") as unopened:
            with self.assertRaises(PermissionError):
                denied.mem_history(1)
            for invalid in (False, 0, "1", 2**63):
                with self.assertRaises(ValueError):
                    allowed.mem_history(invalid)
                with self.assertRaises(ValueError):
                    allowed.mem_history(1, before_version_id=invalid)
            unopened.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_missing_and_legacy_databases_are_not_created_or_migrated(self):
        reader = self.store(allow_memory_history=True)
        self.assertEqual(reader.mem_history(1), _EMPTY)
        self.assertEqual(list(self.path.parent.iterdir()), [])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_LEGACY_SCHEMA.read_text(encoding="utf-8"))
            db.execute("INSERT INTO sessions (id, project) VALUES ('old', 'owner')")
            db.execute("INSERT INTO observations (session_id, title, content) VALUES ('old', 'Old', 'Synthetic')")
        before = self.path.read_bytes()
        opened = []
        connect = sqlite3.connect

        def capture_open(database, *args, **kwargs):
            opened.append((database, kwargs.get("uri")))
            return connect(database, *args, **kwargs)

        with patch("menso.storage.sqlite3.connect", side_effect=capture_open):
            self.assertEqual(reader.mem_history(1), _EMPTY)
        self.assertEqual(opened, [(self.path.resolve().as_uri() + "?mode=ro", True)])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_storage_errors_do_not_surface_historical_text(self):
        reader = self.store(allow_memory_history=True)
        observation_id = reader.mem_save("Before", "Synthetic history")
        reader.mem_update(observation_id, content="After")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE observation_versions SET content = CAST(? AS TEXT)", (b"secret-history-\xff",))
        with self.assertRaisesRegex(sqlite3.Error, r"^Could not read the memory history$"):
            reader.mem_history(observation_id)

    def test_quiescent_wal_history_does_not_create_sidecars(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "memory.sqlite3"
                reader = MemoryStore(path, SessionContext("owner", "reader", allow_memory_history=True))
                if not legacy:
                    reader.mem_save("Old title", "Exact prior version")
                    reader.mem_update(1, content="Replacement")
                with closing(sqlite3.connect(path)) as db:
                    if legacy:
                        db.executescript(_LEGACY_SCHEMA.read_text(encoding="utf-8"))
                    self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
                before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
                self.assertEqual(set(before), {path.name})
                page = reader.mem_history(1)
                if legacy:
                    self.assertEqual(page, _EMPTY)
                else:
                    self.assertEqual([row["content"] for row in page["versions"]], ["Exact prior version"])
                self.assertEqual({p.name: p.read_bytes() for p in path.parent.iterdir()}, before)

    def test_history_includes_commits_in_an_active_wal(self):
        reader = self.store(allow_memory_history=True)
        observation_id = reader.mem_save("Before", "Committed prior text")
        with closing(sqlite3.connect(self.path)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            writer.execute("SELECT COUNT(*) FROM observation_versions").fetchone()
            reader.mem_update(observation_id, content="After")
            names = {path.name for path in self.path.parent.iterdir()}
            self.assertIn(self.path.name + "-wal", names)
            self.assertEqual([row["content"] for row in reader.mem_history(observation_id)["versions"]],
                             ["Committed prior text"])
            self.assertEqual({path.name for path in self.path.parent.iterdir()}, names)

    def test_history_does_not_recreate_sidecars_when_last_writer_closes(self):
        reader = self.store(allow_memory_history=True)
        observation_id = reader.mem_save("Old title", "Exact prior version")
        connect = sqlite3.connect
        with closing(connect(self.path)) as existing:
            self.assertEqual(existing.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            existing.execute("BEGIN")
            existing.execute("SELECT id FROM observations").fetchall()
            reader.mem_update(observation_id, content="Replacement")
            closed = False
            after_close = {}

            def close_writer_then_open(*args, **kwargs):
                nonlocal closed, after_close
                if not closed:
                    existing.close()
                    closed = True
                    after_close = {p.name: p.stat().st_ino for p in self.path.parent.iterdir()}
                return connect(*args, **kwargs)

            with patch("menso.storage.sqlite3.connect", side_effect=close_writer_then_open):
                page = reader.mem_history(observation_id)
        self.assertTrue(closed)
        self.assertEqual([row["content"] for row in page["versions"]], ["Exact prior version"])
        self.assertEqual({p.name: p.stat().st_ino for p in self.path.parent.iterdir()}, after_close)

    def test_exactly_five_versions_have_no_continuation_cursor(self):
        reader = self.store(allow_memory_history=True)
        memory = reader.mem_save("Synthetic title", "Revision 0")
        for revision in range(1, 6):
            reader.mem_update(memory, content=f"Revision {revision}")
        page = reader.mem_history(memory)
        self.assertEqual(set(page), {"versions"})
        self.assertEqual([row["content"] for row in page["versions"]], [f"Revision {i}" for i in range(4, -1, -1)])

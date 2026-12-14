import curses
import base64
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from menso import MemoryStore, SessionContext, tui


class ByteScreen:
    encoding = "utf-8"

    def __init__(self, keys, size):
        self.keys = iter(keys)
        self.frames = []
        self.size = size

    def getmaxyx(self):
        return self.size

    def erase(self):
        self.lines = {}

    def addstr(self, row, column, text):
        self.lines[row] = text

    def refresh(self):
        self.frames.append("\n".join(self.lines.get(row, "") for row in range(max(self.lines) + 1)))

    def getch(self):
        return next(self.keys)


class ScriptedScreen(ByteScreen):
    def get_wch(self):
        key = next(self.keys)
        if isinstance(key, str):
            return key
        return chr(key) if 0 <= key < 256 else key


class TuiTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-tui-")
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        self.config = self.home / ".config" / "menso" / "tui-projects.json"
        self.paths = {key: self.home / f"{key}.sqlite3" for key in ("alpha", "beta")}
        self.directory = self.home / "repo"
        self.directory.mkdir()
        self.subdir = self.directory / "nested"
        self.subdir.mkdir()
        self.write_projects(self.paths)

    def write_projects(self, paths):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps({key: str(path) for key, path in paths.items()}))
        self.config.chmod(0o600)

    def local_project(self, project):
        config = self.directory / ".menso" / "config.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"project": project}))

    def save(self, database, project, title, content="Content not shown in the TUI"):
        store = MemoryStore(self.paths[database], SessionContext(project, f"seed-{project}"))
        return store.mem_save(title, content)

    def run_tui(self, *keys, size=(24, 100), screen_type=ScriptedScreen, dashboard=False):
        screen = screen_type((*keys, ord("q")), size)
        with patch("menso.tui.Path.cwd", return_value=self.subdir), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("sys.stdout.isatty", return_value=True), \
                patch("menso.session.uuid4", side_effect=AssertionError("Generated a session ID")), \
                patch("curses.wrapper", side_effect=lambda run, *args: run(screen, *args, dashboard=dashboard)):
            self.assertEqual(tui.main(), 0)
        return screen.frames

    def test_dashboard_scopes_stats_and_opens_recents(self):
        self.local_project("alpha")
        self.write_projects({"alpha": self.paths["alpha"], "beta": self.paths["alpha"]})
        self.save("alpha", "alpha", "Alpha title", "Visible preview")
        self.save("alpha", "beta", "Foreign title", "Foreign preview")
        home, recent = self.run_tui(ord("\n"), dashboard=True)
        self.assertIn("MenSo | Dashboard", home)
        self.assertIn("Sessions: 1", home)
        self.assertIn("Memories: 1", home)
        self.assertIn("Alpha title", recent)
        self.assertIn("Visible preview", recent)
        self.assertNotIn("Foreign", home + recent)

    def test_compact_dashboard_keeps_stats_visible_during_navigation(self):
        self.local_project("alpha")
        self.save("alpha", "alpha", "Alpha title")
        frames = self.run_tui(ord("j"), ord("j"), ord("k"), size=(6, 100), dashboard=True)
        self.assertTrue(all("Memories: 1" in frame for frame in frames))
        self.assertIn("> Sessions", frames[2])

    def test_session_detail_does_not_render_summary_from_stale_selection(self):
        self.local_project("alpha")
        self.write_projects({"alpha": self.paths["alpha"], "beta": self.paths["alpha"]})
        store = MemoryStore(self.paths["alpha"], SessionContext("alpha", "owned"))
        store.mem_session_summary("STALE SESSION SUMMARY")
        original = tui._read_view

        def reassign(project, database, view, key=None):
            if view == "session":
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute("UPDATE sessions SET project = ? WHERE id = ?", ("beta", key))
            return original(project, database, view, key)

        with patch.object(tui, "_read_view", side_effect=reassign):
            frames = self.run_tui(ord("v"), ord("\n"), dashboard=True)
        self.assertIn("STALE SESSION SUMMARY", frames[1])
        self.assertIn("Session detail", frames[2])
        self.assertNotIn("STALE SESSION SUMMARY", frames[2])

    def test_session_and_timeline_navigation_never_shows_foreign_project(self):
        self.local_project("alpha")
        self.write_projects({"alpha": self.paths["alpha"], "beta": self.paths["alpha"]})
        self.save("alpha", "alpha", "Alpha first")
        self.save("alpha", "alpha", "Alpha second")
        self.save("alpha", "beta", "Foreign")
        frames = self.run_tui(ord("v"), ord("\n"), ord("t"), 27, dashboard=True)
        self.assertIn("Sessions", frames[1])
        self.assertIn("[active]", frames[1])
        self.assertIn("Session detail", frames[2])
        self.assertIn("Alpha second", frames[2])
        self.assertIn("Timeline", frames[3])
        self.assertIn("Alpha first", frames[3])
        self.assertEqual(frames[4], frames[2])
        self.assertNotIn("Foreign", "\n".join(frames))

    def test_copy_only_after_explicit_key_and_from_selected_project(self):
        self.local_project("alpha")
        self.save("alpha", "alpha", "Alpha", "Only this body")
        with patch("menso.tui._copy_clipboard", return_value=True, create=True) as copy:
            frames = self.run_tui(ord("\n"), ord("c"), dashboard=True)
        copy.assert_called_once_with("Only this body")
        self.assertIn("Copy sent to terminal.", frames[-1])

    def test_clipboard_request_encodes_control_characters_instead_of_emitting_them(self):
        body = "Fixture\x1b]52;c;unexpected\x07"
        stream = io.StringIO()
        with patch.object(stream, "isatty", return_value=True), patch("sys.stdout", stream):
            self.assertTrue(tui._copy_clipboard(body))
        self.assertEqual(stream.getvalue(), "\x1b]52;c;" + base64.b64encode(body.encode()).decode() + "\x07")

    def test_timeline_and_copy_recheck_stale_rows_against_active_project(self):
        self.local_project("alpha")
        foreign = self.save("alpha", "beta", "Foreign title", "FOREIGN-ONLY")
        original = tui._read_view

        def fake(project, database, view, key=None):
            if view == "recent":
                return [{"id": foreign, "title": "Stale result"}]
            return original(project, database, view, key)

        with patch.object(tui, "_read_view", side_effect=fake), patch.object(tui, "_copy_clipboard") as copy:
            frames = self.run_tui(ord("\n"), ord("c"), ord("t"), dashboard=True)
        copy.assert_not_called()
        self.assertIn("Could not copy memory.", frames[-2])
        self.assertIn("No timeline memories.", frames[-1])
        self.assertNotIn("FOREIGN-ONLY", "\n".join(frames))

    def test_startup_and_switch_show_only_the_selected_projects_titles(self):
        self.local_project("alpha")
        self.save("alpha", "alpha", "Alpha title", "Alpha private preview")
        self.save("beta", "beta", "Beta title")
        self.save("beta", "not-enabled", "Foreign title")
        before = {path: path.read_bytes() for path in self.paths.values()}

        start, selector, moved, switched = self.run_tui(ord("p"), curses.KEY_DOWN, ord("\n"))

        self.assertIn("Project: alpha", start)
        self.assertIn("Alpha title", start)
        self.assertIn("p", start)
        self.assertIn("> alpha", selector)
        self.assertIn("> beta", moved)
        self.assertIn("Enter", moved)
        self.assertNotIn("not-enabled", moved)
        self.assertIn("Project: beta", switched)
        self.assertIn("Beta title", switched)
        for hidden in ("Alpha title", "Foreign title", "Alpha private preview"):
            self.assertNotIn(hidden, switched)
        self.assertEqual({path: path.read_bytes() for path in self.paths.values()}, before)

    def test_cancel_keeps_active_project_without_reading_highlighted_one(self):
        self.local_project("beta")
        self.save("beta", "beta", "Beta title")
        self.save("alpha", "alpha", "Alpha title")
        with patch.object(tui, "_read_view", wraps=tui._read_view) as read:
            start, _, moved, cancelled = self.run_tui(ord("p"), curses.KEY_UP, 27)
        self.assertIn("> alpha", moved)
        self.assertEqual(cancelled, start)
        self.assertIn("Beta title", cancelled)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(read.call_args.args[0], "beta")

    def test_startup_without_selection_opens_selector_without_opening_a_database(self):
        self.local_project("not-enabled")
        self.save("alpha", "alpha", "Do not load yet")
        with patch("sqlite3.connect", side_effect=AssertionError("Opened SQLite")), \
                patch.object(MemoryStore, "mem_context", side_effect=AssertionError("Read context")):
            selector, cancelled = self.run_tui(27)
        self.assertIn("Select a project", selector)
        self.assertIn("alpha", selector)
        self.assertIn("beta", selector)
        self.assertNotIn("Do not load yet", selector)
        self.assertIn("No project selected", cancelled)
        self.assertFalse(self.paths["beta"].exists())

    def test_failed_switch_does_not_keep_stale_titles_and_missing_base_is_empty(self):
        self.local_project("alpha")
        self.save("alpha", "alpha", "Alpha title")
        self.paths["beta"].write_bytes(b"not a database")
        before = self.paths["beta"].read_bytes()

        *_, failed = self.run_tui(ord("p"), curses.KEY_DOWN, curses.KEY_ENTER)
        self.assertIn("Project: beta", failed)
        self.assertIn("Could not read recent memories", failed)
        self.assertNotIn("Alpha title", failed)
        self.assertEqual(self.paths["beta"].read_bytes(), before)

        self.paths["beta"].unlink()
        *_, empty = self.run_tui(ord("p"), curses.KEY_DOWN, ord("\r"))
        self.assertIn("No recent memories", empty)
        self.assertNotIn("Could not read", empty)
        self.assertNotIn("Alpha title", empty)
        self.assertFalse(self.paths["beta"].exists())

    def test_empty_allowlist_shows_setup_hint_without_reading_context(self):
        self.write_projects({})
        with patch.object(MemoryStore, "mem_context", side_effect=AssertionError("Read context")):
            frame, = self.run_tui()
        self.assertIn("No projects enabled", frame)
        self.assertIn("~/.config/menso/tui-projects.json", frame)

    def test_switches_by_project_key_even_when_projects_share_a_database(self):
        self.local_project("alpha")
        shared = self.paths["alpha"]
        self.write_projects({"alpha": shared, "beta": shared})
        self.save("alpha", "alpha", "Alpha title")
        self.save("alpha", "beta", "Beta title")
        before = shared.read_bytes()

        start, _, _, switched = self.run_tui(ord("p"), curses.KEY_DOWN, ord("\r"))

        self.assertIn("Alpha title", start)
        self.assertNotIn("Beta title", start)
        self.assertIn("Project: beta", switched)
        self.assertIn("Beta title", switched)
        self.assertNotIn("Alpha title", switched)
        self.assertEqual(shared.read_bytes(), before)
        self.assertFalse(self.paths["beta"].exists())

    def test_enter_opens_selected_id_even_when_titles_match(self):
        self.local_project("alpha")
        selected_id = self.save("alpha", "alpha", "Same title", "Selected memory body")
        self.save("alpha", "alpha", "Same title", "Other memory body")
        store = MemoryStore(self.paths["alpha"], SessionContext("alpha", "fixture-reader"))
        created_at = store.mem_get_observation(selected_id)["created_at"]
        before = self.paths["alpha"].read_bytes()

        with patch.object(MemoryStore, "mem_get_observation", autospec=True,
                          side_effect=MemoryStore.mem_get_observation) as read:
            _, selected, detail, returned = self.run_tui(curses.KEY_DOWN, ord("\n"), 27)

        self.assertEqual(read.call_count, 1)
        self.assertEqual(read.call_args.args[1], selected_id)
        self.assertIn("> Same title", selected)
        self.assertIn("Same title", detail)
        self.assertIn(f"Created: {created_at}", detail)
        self.assertIn("Selected memory body", detail)
        self.assertNotIn("Other memory body", detail)
        self.assertEqual(returned, selected)
        self.assertEqual(self.paths["alpha"].read_bytes(), before)

    def test_scrolls_to_end_of_wrapped_content_and_restores_list_viewport(self):
        self.local_project("alpha")
        first_line = "界" * 30 + "LINE-ONE-END"
        body = first_line + "\r\n\r\n" + "Control:\x1b[31m\x00\x07\r\n" + "x" * 160 + "\nEND-OF-MEMORY"
        self.save("alpha", "alpha", "Long memory", body)
        for index in range(7):
            self.save("alpha", "alpha", f"Recent {index}")

        frames = self.run_tui(*([curses.KEY_DOWN] * 7), ord("\r"),
                              *([curses.KEY_DOWN] * 30), 27, size=(7, 40))
        selected, first_detail, *scrolled, returned = frames[7:]
        self.assertIn("> Long memory", selected)
        self.assertNotIn("Recent 6", selected)
        self.assertNotIn("END-OF-MEMORY", first_detail)
        self.assertIn("END-OF-MEMORY", scrolled[-1])
        self.assertTrue(any("LINE-ONE-END\n\n" in frame for frame in scrolled))
        self.assertTrue(all(not any(char in frame for char in "\r\x1b\x00\x07") for frame in scrolled))
        self.assertEqual(returned, selected)

    def test_enter_does_not_read_detail_for_empty_list(self):
        self.local_project("alpha")
        with patch.object(MemoryStore, "mem_get_observation",
                          side_effect=AssertionError("Read detail for empty list")):
            start, after_enter = self.run_tui(curses.KEY_ENTER)
        self.assertIn("No recent memories", start)
        self.assertEqual(after_enter, start)
        self.assertFalse(self.paths["alpha"].exists())

    def test_missing_and_failed_detail_reads_return_to_recent_selection(self):
        self.local_project("alpha")
        self.save("alpha", "alpha", "Selected title", "Never show content")
        for result, error, message in (
            (None, None, "Memory is no longer available"),
            (None, sqlite3.OperationalError("private diagnostic"), "Could not read memory detail"),
        ):
            with self.subTest(message=message):
                with patch.object(MemoryStore, "mem_get_observation", return_value=result,
                                  side_effect=error):
                    start, detail, returned = self.run_tui(ord("\n"), 27)
                self.assertIn(message, detail)
                self.assertNotIn("Never show content", detail)
                self.assertNotIn("private diagnostic", detail)
                self.assertEqual(returned, start)

    def test_switch_discards_previous_selection_and_detail_in_shared_database(self):
        self.local_project("alpha")
        shared = self.paths["alpha"]
        self.write_projects({"alpha": shared, "beta": shared})
        self.save("alpha", "alpha", "Alpha older", "ALPHA-PRIVATE")
        self.save("alpha", "alpha", "Alpha newer")
        self.save("alpha", "beta", "Beta older")
        self.save("alpha", "beta", "Beta newer", "BETA-PRIVATE")
        before = shared.read_bytes()

        frames = self.run_tui(curses.KEY_DOWN, ord("\n"), 27, ord("p"),
                              curses.KEY_DOWN, ord("\n"), ord("\n"))

        self.assertIn("ALPHA-PRIVATE", frames[2])
        self.assertIn("> Beta newer", frames[-2])
        self.assertIn("BETA-PRIVATE", frames[-1])
        self.assertTrue(all("ALPHA-PRIVATE" not in frame for frame in frames[-2:]))
        self.assertEqual(shared.read_bytes(), before)

    def test_detail_preserves_unicode_spaces(self):
        self.local_project("alpha")
        content = "Garde\u00a0ceci\n列\u3000値"
        self.save("alpha", "alpha", "Typography", content)

        _, detail, _ = self.run_tui(ord("\n"), 27, size=(8, 42))

        self.assertIn(content, detail)

    def test_invalid_cached_id_shows_recoverable_error(self):
        self.local_project("alpha")
        path = self.paths["alpha"]
        observation_id = self.save("alpha", "alpha", "Imported title", "Hidden body")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE observations SET id = 0 WHERE id = ?", (observation_id,))
        before = path.read_bytes()

        recent, detail, returned = self.run_tui(ord("\n"), 27)

        self.assertIn("Could not read memory detail.", detail)
        self.assertNotIn("Hidden body", detail)
        self.assertEqual(returned, recent)
        self.assertEqual(path.read_bytes(), before)

    def test_stale_recent_id_cannot_show_foreign_row(self):
        self.local_project("alpha")
        foreign_id = self.save("alpha", "foreign", "Foreign title", "FOREIGN-ONLY")
        before = self.paths["alpha"].read_bytes()

        with patch.object(tui, "_read_view", return_value=[{"id": foreign_id, "title": "Stale title"}]):
            recent, detail, returned = self.run_tui(ord("\n"), 27)

        self.assertIn("Memory is no longer available.", detail)
        self.assertNotIn("FOREIGN-ONLY", detail)
        self.assertEqual(returned, recent)
        self.assertEqual(self.paths["alpha"].read_bytes(), before)

    def test_search_uses_project_and_service_order_in_shared_database(self):
        self.local_project("alpha")
        shared = self.paths["alpha"]
        self.write_projects({"alpha": shared, "beta": shared})
        query = "pq café"
        self.save("alpha", "alpha", "Alpha first", query)
        self.save("alpha", "alpha", "Alpha second", query)
        self.save("alpha", "beta", "Beta only", query)
        store = MemoryStore(shared, SessionContext("alpha", "fixture-reader"))
        expected = [row["title"] for row in store.mem_search(query)]
        before = shared.read_bytes()

        with patch.object(tui, "_read_search", wraps=tui._read_search) as search:
            results = self.run_tui(ord("/"), *map(ord, query), ord("\n"))[-1]

        self.assertEqual(search.call_count, 1)
        self.assertEqual(search.call_args.args[2], query)
        self.assertIn("Project: alpha", results)
        self.assertIn(f"Query: {query}", results)
        rows = [line[2:] for line in results.splitlines() if line.startswith(("> ", "  "))]
        self.assertEqual(rows, expected)
        self.assertNotIn("Beta only", results)
        self.assertEqual(shared.read_bytes(), before)
        self.assertFalse(self.paths["beta"].exists())

    def test_cancel_and_blank_search_do_not_call_service(self):
        self.local_project("alpha")
        with patch.object(tui, "_read_search", side_effect=AssertionError("Searched")):
            start, prompt, after_empty, _, _, after_spaces, _, _, cancelled = self.run_tui(
                ord("/"), ord("\n"), ord(" "), ord(" "), curses.KEY_ENTER, ord("p"), ord("q"), 27,
            )
        self.assertIn("Query:", prompt)
        self.assertEqual(after_empty, prompt)
        self.assertIn("Query:", after_spaces)
        self.assertEqual(cancelled, start)
        self.assertFalse(self.paths["alpha"].exists())

    def test_search_distinguishes_empty_results_from_read_error(self):
        self.local_project("alpha")
        path = self.paths["alpha"]
        keys = (ord("/"), *map(ord, "needle"), ord("\n"), ord("\n"), 27)
        with patch.object(MemoryStore, "mem_get_observation", side_effect=AssertionError("Read detail")):
            start, *_, empty, after_enter, returned = self.run_tui(*keys)
            self.assertIn("No search results", empty)
            self.assertEqual(after_enter, empty)
            self.assertEqual(returned, start)
            self.assertFalse(path.exists())

            path.write_bytes(b"not a database")
            broken, *_, failed, after_enter, returned = self.run_tui(*keys)
            self.assertIn("Could not search memories", failed)
            self.assertNotIn("No search results", failed)
            self.assertEqual(after_enter, failed)
            self.assertEqual(returned, broken)
            self.assertEqual(path.read_bytes(), b"not a database")

    def test_search_detail_and_cancelled_selector_restore_result_viewport(self):
        self.local_project("alpha")
        for index in range(7):
            self.save("alpha", "alpha", f"Match {index}", f"needle\nBODY-{index}")
        store = MemoryStore(self.paths["alpha"], SessionContext("alpha", "fixture-reader"))
        expected = store.mem_search("needle")[-1]
        with patch.object(MemoryStore, "mem_get_observation", autospec=True,
                          side_effect=MemoryStore.mem_get_observation) as read:
            frames = self.run_tui(ord("/"), *map(ord, "needle"), ord("\n"),
                                  *([curses.KEY_DOWN] * 6), ord("\n"), 27,
                                  ord("p"), curses.KEY_DOWN, 27, 27, size=(8, 60))

        start, selected, detail, returned, cancelled, recent = (
            frames[0], frames[-7], frames[-6], frames[-5], frames[-2], frames[-1]
        )
        self.assertIn(f"> {expected['title']}", selected)
        self.assertIn("Query: needle", selected)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(read.call_args.args[1], expected["id"])
        self.assertIn(expected["content"].splitlines()[-1], detail)
        self.assertEqual(returned, selected)
        self.assertEqual(cancelled, selected)
        self.assertEqual(recent, start)

    def test_switch_from_results_discards_query_even_if_new_project_cannot_be_read(self):
        self.local_project("alpha")
        self.save("alpha", "alpha", "Alpha private", "needle")
        self.save("beta", "beta", "Beta recent")
        keys = (ord("/"), *map(ord, "needle"), ord("\n"), ord("p"), curses.KEY_DOWN, ord("\n"))

        for broken in (False, True):
            with self.subTest(broken=broken):
                if broken:
                    self.paths["beta"].write_bytes(b"not a database")
                before = {path: path.read_bytes() for path in self.paths.values()}
                *_, results, _, _, switched = self.run_tui(*keys)
                self.assertIn("Alpha private", results)
                self.assertIn("Query: needle", results)
                self.assertIn("Project: beta", switched)
                self.assertIn("Could not read recent memories" if broken else "Beta recent", switched)
                self.assertNotIn("Alpha private", switched)
                self.assertNotIn("needle", switched)
                self.assertEqual({path: path.read_bytes() for path in self.paths.values()}, before)

    def test_search_supports_byte_only_terminal_input(self):
        self.local_project("alpha")
        query = "pq café"
        self.save("alpha", "alpha", "Local match", query)
        before = self.paths["alpha"].read_bytes()

        result = self.run_tui(ord("/"), *query.encode("utf-8"), ord("\n"),
                              screen_type=ByteScreen)[-1]

        self.assertIn(f"Query: {query}", result)
        self.assertIn("> Local match", result)
        self.assertEqual(self.paths["alpha"].read_bytes(), before)

    def test_search_preserves_non_joiner_for_service_but_not_for_display(self):
        self.local_project("alpha")
        query = "می\u200cروم"
        self.save("alpha", "alpha", "Exact match", query)
        self.save("alpha", "alpha", "Stripped decoy", query.replace("\u200c", ""))
        before = self.paths["alpha"].read_bytes()

        result = self.run_tui(ord("/"), *query, ord("\n"))[-1]

        self.assertIn("> Exact match", result)
        self.assertNotIn("Stripped decoy", result)
        self.assertNotIn("\u200c", result)
        self.assertEqual(self.paths["alpha"].read_bytes(), before)

    def test_three_row_search_keeps_outcome_visible(self):
        self.local_project("alpha")
        path = self.paths["alpha"]
        self.save("alpha", "alpha", "Visible result", "needle")
        for query, outcome in (("needle", "> Visible result"),
                               ("absent", "No search results."),
                               ("failed", "Could not search memories.")):
            with self.subTest(query=query):
                if query == "failed":
                    path.write_bytes(b"not a database")
                before = path.read_bytes()
                result = self.run_tui(ord("/"), *map(ord, query), ord("\n"), size=(3, 100))[-1]
                self.assertIn("Project: alpha", result)
                self.assertIn(f"Query: {query}", result)
                self.assertIn(outcome, result)
                self.assertEqual(path.read_bytes(), before)

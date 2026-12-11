"""Browse recent MenSo memories in a local, read-only terminal UI."""

import codecs
import curses
import sqlite3
import sys
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .service import MemoryStore
from .session import SessionContext
from .tui_projects import TuiProjectsError, load_tui_projects


_ENTER = (curses.KEY_ENTER, ord("\n"), ord("\r"))
_READ_ERRORS = (sqlite3.Error, OSError, UnicodeError, RuntimeError)


@dataclass
class _MemoryList:
    items: list[tuple[int, str]] | None
    selected: int = 0
    top: int = 0

    def rows(self, visible: int) -> list[str]:
        if not self.items:
            return []
        self.top = min(self.top, self.selected, max(0, len(self.items) - visible))
        self.top = max(self.top, self.selected - visible + 1)
        return [
            f"{'> ' if index == self.selected else '  '}{title}"
            for index, (_, title) in enumerate(self.items[self.top:self.top + visible], self.top)
        ]


def _project_store(project: str, database: Path) -> MemoryStore:
    # Reads need a context but do not register a session.
    return MemoryStore(database, SessionContext(project, "menso-tui-read-only"))


def _read_recent(project: str, database: Path) -> list[tuple[int, str]] | None:
    try:
        observations = _project_store(project, database).mem_context()["observations"]
        return [(int(row["id"]), str(row["title"])) for row in observations]
    except _READ_ERRORS:
        return None


def _read_search(project: str, database: Path, query: str) -> list[tuple[int, str]] | None:
    try:
        matches = _project_store(project, database).mem_search(query)
        return [(int(row["id"]), str(row["title"])) for row in matches]
    except _READ_ERRORS + (ValueError,):
        return None


def _wrap_line(text: str, columns: int) -> Iterator[str]:
    """Sanitize a logical line and wrap it to the terminal's column budget."""
    line = []
    cells = 0
    for char in text:
        category = unicodedata.category(char)
        if category in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            char = " "
        if category in {"Mn", "Me"}:
            width = 0
        else:
            width = 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1
        if cells + width > columns:
            yield "".join(line)
            line, cells = [], 0
        line.append(char)
        cells += width
    yield "".join(line)


def _draw(screen, heading: str, rows: list[str], keys: str) -> None:
    height, width = screen.getmaxyx()
    screen.erase()
    if height > 0 and width > 1:
        lines = [heading, *rows[:height - 2], keys] if height > 1 else [keys]
        for row, text in enumerate(lines):
            # The first wrapped line fits without writing the lower-right cell.
            safe = next(_wrap_line(text, width - 1))
            if safe:
                screen.addstr(row, 0, safe)
    screen.refresh()


def _show_detail(screen, project: str, database: Path, observation_id: int) -> bool:
    """Run the detail view. Return True if the user quits the application."""
    try:
        memory = _project_store(project, database).mem_get_observation(observation_id)
    except _READ_ERRORS + (ValueError,):
        logical_lines = ["Could not read memory detail."]
    else:
        if memory is None:
            logical_lines = ["Memory is no longer available."]
        else:
            body = str(memory["content"]).replace("\r\n", "\n").replace("\r", "\n")
            logical_lines = [str(memory["title"]), f"Created: {memory['created_at']}", "", *body.split("\n")]

    top = 0
    previous_width = 0
    wrapped: list[str] = []
    while True:
        height, width = screen.getmaxyx()
        if width != previous_width:
            wrapped = [
                line for text in logical_lines for line in _wrap_line(text, max(2, width - 1))
            ]
            previous_width = width
        visible = max(1, height - 2)
        last_top = max(0, len(wrapped) - visible)
        top = min(top, last_top)
        _draw(screen, "Memory detail", wrapped[top:top + visible], "Up/Down Scroll | Esc Back | q Quit")
        key = screen.getch()
        if key in (ord("q"), -1):
            return True
        if key == 27:
            return False
        if key == curses.KEY_UP:
            top = max(0, top - 1)
        elif key == curses.KEY_DOWN:
            top = min(last_top, top + 1)


def _search_keys(screen) -> Iterator[str | int]:
    wide = getattr(screen, "get_wch", None)
    if wide is not None:
        while True:
            try:
                yield wide()
            except curses.error:
                return

    # Some curses builds expose bytes and key codes, but no wide input method.
    decoder = codecs.getincrementaldecoder(getattr(screen, "encoding", None) or "utf-8")(errors="ignore")
    while True:
        key = screen.getch()
        if key == -1:
            return
        if key >= 256:
            yield key
        else:
            yield from decoder.decode(bytes((key,)))


def _search_input(screen, project: str) -> str | None:
    """Return a nonblank query as typed, or None when cancelled."""
    draft = ""
    keys = _search_keys(screen)
    while True:
        height, width = screen.getmaxyx()
        lines = list(_wrap_line(f"Query: {draft}", max(2, width - 1)))
        _draw(screen, f"Project: {project} | Search", lines[-max(1, height - 2):], "Enter Search | Esc Cancel")
        key = next(keys, None)
        if key is None or key == "\x1b":
            return None
        if key in (curses.KEY_ENTER, "\n", "\r"):
            if draft.strip():
                return draft
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            draft = draft[:-1]
        elif isinstance(key, str) and unicodedata.category(key) not in {"Cc", "Cs", "Zl", "Zp"}:
            draft += key


def _run(screen, projects: dict[str, Path], active: str | None) -> None:
    names = list(projects)
    cursor = 0 if active is None and names else None
    recent = _MemoryList(_read_recent(active, projects[active]) if active is not None else [])
    search: tuple[str, _MemoryList] | None = None

    while True:
        current = recent if search is None else search[1]
        if cursor is not None:
            height, _ = screen.getmaxyx()
            visible = max(1, height - 2)
            start = max(0, cursor - visible + 1)
            options = [
                f"{'> ' if index == cursor else '  '}{name}"
                for index, name in enumerate(names[start:start + visible], start)
            ]
            _draw(screen, "Select a project", options, "Up/Down Move | Enter Select | Esc Cancel | q Quit")
        elif not names:
            _draw(screen, "No projects enabled", ["Add projects to ~/.config/menso/tui-projects.json."], "q Quit")
        elif active is None:
            _draw(screen, "No project selected", [], "p Projects | q Quit")
        else:
            height, _ = screen.getmaxyx()
            heading = f"Project: {active}"
            prefix = []
            if search is not None:
                query_label = f"Query: {search[0]}"
                if height < 4:
                    heading += f" | {query_label}"
                else:
                    prefix = [query_label]
            if current.items is None:
                rows = ["Could not read recent memories." if search is None else "Could not search memories."]
            elif not current.items:
                rows = ["No recent memories." if search is None else "No search results."]
            else:
                rows = current.rows(max(1, height - 2 - len(prefix)))
            navigation = "Up/Down Move | Enter Open | " if current.items else ""
            action = "/ Search" if search is None else "Esc Recent"
            _draw(screen, heading, prefix + rows, f"{navigation}{action} | p Projects | q Quit")

        key = screen.getch()
        if key in (ord("q"), -1):
            return
        if cursor is None:
            if key == ord("p") and names:
                cursor = names.index(active) if active is not None else 0
            elif key == 27 and search is not None:
                search = None
            elif key == ord("/") and active is not None and search is None:
                query = _search_input(screen, active)
                if query is not None:
                    search = query, _MemoryList(_read_search(active, projects[active], query))
            elif active is not None and current.items:
                if key == curses.KEY_UP:
                    current.selected = max(0, current.selected - 1)
                elif key == curses.KEY_DOWN:
                    current.selected = min(len(current.items) - 1, current.selected + 1)
                elif key in _ENTER:
                    if _show_detail(screen, active, projects[active], current.items[current.selected][0]):
                        return
        elif key == 27:
            cursor = None
        elif key == curses.KEY_UP:
            cursor = max(0, cursor - 1)
        elif key == curses.KEY_DOWN:
            cursor = min(len(names) - 1, cursor + 1)
        elif key in _ENTER:
            selected = names[cursor]
            if active != selected:
                active, recent = selected, _MemoryList(_read_recent(selected, projects[selected]))
                search = None
            cursor = None


def main() -> int:
    try:
        projects, initial = load_tui_projects(Path.cwd())
    except (TuiProjectsError, OSError) as exc:
        print(f"MenSo TUI: {exc}", file=sys.stderr)
        print("See the README for ~/.config/menso/tui-projects.json setup.", file=sys.stderr)
        return 1
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("MenSo TUI requires an interactive terminal.", file=sys.stderr)
        return 1
    try:
        curses.wrapper(_run, projects, initial)
    except curses.error:
        print("MenSo TUI: terminal unavailable.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Explore MenSo memories in a local, project-scoped, read-only terminal UI."""

import base64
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
from .storage import SQLiteStorage
from .tui_projects import TuiProjectsError, load_tui_projects


_ENTER = (curses.KEY_ENTER, ord("\n"), ord("\r"))
_READ_ERRORS = (sqlite3.Error, OSError, UnicodeError, RuntimeError)
_UP = (curses.KEY_UP, ord("k"))
_DOWN = (curses.KEY_DOWN, ord("j"))
_BACK = (27, ord("q"))
_SEARCH = (ord("/"), ord("s"))
_MENU = ("Recent memories", "Search", "Sessions")


@dataclass
class _View:
    kind: str
    items: list[dict] | None = None
    label: str = ""
    detail: dict | None = None
    selected: int = 0
    top: int = 0
    notice: str = ""

    def rows(self, visible: int) -> list[str]:
        if not self.items:
            return []
        preview = visible >= 10 and self.kind != "timeline"
        count = visible // 2 if preview else visible
        self.top = min(self.top, self.selected, max(0, len(self.items) - count))
        self.top = max(self.top, self.selected - count + 1)
        rows = []
        for index, item in enumerate(self.items[self.top:self.top + count], self.top):
            title = item.get("title") or item.get("summary") or item["id"]
            if self.kind == "sessions" and item["active"]:
                title = f"{title} [active]"
            rows.append(f"{'> ' if index == self.selected else '  '}{title}")
            if preview:
                body = " ".join(str(item.get("content") or item.get("started_at") or "").split())
                badge = "[active] " if self.kind != "sessions" and item.get("active") else ""
                rows.append(f"↳ {badge}{body}")
        return rows


def _project_store(project: str, database: Path) -> MemoryStore:
    # Reads need a context but do not register a session.
    return MemoryStore(database, SessionContext(project, "menso-tui-read-only"))


def _read_view(project: str, database: Path, view: str, key: str | int | None = None) -> list[dict] | None:
    try:
        return SQLiteStorage(database).tui_rows(project, view, key)
    except _READ_ERRORS + (ValueError,):
        return None


def _read_search(project: str, database: Path, query: str) -> list[dict] | None:
    try:
        return SQLiteStorage(database).search(project, query, guarded=True)
    except _READ_ERRORS + (ValueError,):
        return None


def _copy_clipboard(body: str) -> bool:
    """Request a clipboard copy on explicit user action; no shell or file writes."""
    data = body.encode("utf-8")
    if not data or len(data) > 74_994 or not sys.stdout.isatty() or "\0" in body:
        return False
    try:
        sys.stdout.write("\x1b]52;c;" + base64.b64encode(data).decode("ascii") + "\x07")
        sys.stdout.flush()
    except OSError:
        return False
    return True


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


def _palette() -> tuple[int, int, int]:
    try:
        if not curses.has_colors():
            return (0, 0, 0)
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_YELLOW, -1)
        return (curses.color_pair(1) | curses.A_BOLD,
                curses.color_pair(2) | curses.A_BOLD, curses.color_pair(1) | curses.A_DIM)
    except curses.error:
        return (0, 0, 0)


def _draw(screen, heading: str, rows: list[str], keys: str,
          palette: tuple[int, int, int] = (0, 0, 0)) -> None:
    height, width = screen.getmaxyx()
    screen.erase()
    if height > 0 and width > 1:
        lines = [heading, *rows[:height - 2], keys] if height > 1 else [keys]
        for row, text in enumerate(lines):
            # The first wrapped line fits without writing the lower-right cell.
            safe = next(_wrap_line(text, width - 1))
            if safe:
                style = palette[0] if row == 0 else (
                    palette[2] if row == len(lines) - 1 or safe.startswith("↳ ") else
                    palette[1] if safe.startswith("> ") else 0
                )
                if style:
                    screen.addstr(row, 0, safe, style)
                else:
                    screen.addstr(row, 0, safe)
    screen.refresh()


def _detail(project: str, database: Path, observation_id: int) -> _View:
    try:
        memory = _project_store(project, database).mem_get_observation(observation_id)
    except _READ_ERRORS + (ValueError,):
        return _View("detail", label="Could not read memory detail.")
    if memory is None:
        return _View("detail", label="Memory is no longer available.")
    return _View("detail", detail=memory)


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


def _search_input(screen, project: str, palette=(0, 0, 0)) -> str | None:
    """Return a nonblank query as typed, or None when cancelled."""
    draft = ""
    keys = _search_keys(screen)
    while True:
        height, width = screen.getmaxyx()
        lines = list(_wrap_line(f"Query: {draft}", max(2, width - 1)))
        _draw(screen, f"Project: {project} | Search", lines[-max(1, height - 2):], "Enter Search | Esc Cancel", palette)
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


def _render(screen, project: str, view: _View, palette) -> int:
    height, width = screen.getmaxyx()
    visible = max(1, height - 2)
    if view.kind == "dashboard":
        stats = view.items[0] if view.items else dict(sessions=0, memories=0, prompts=0)
        status = ("Could not read project statistics." if view.items is None else
                  f"Sessions: {stats['sessions']}  |  Memories: {stats['memories']}  |  Prompts: {stats['prompts']}")
        menu = [f"{'> ' if i == view.selected else '  '}{label}" for i, label in enumerate(_MENU)]
        if visible < len(menu) + 2:
            slots = max(1, visible - 1)
            start = max(0, view.selected - slots + 1)
            rows = [status, *menu[start:start + slots]] if visible > 1 else [menu[view.selected]]
        else:
            rows = [f"Project: {project}", status, *menu]
        title = ("MenSo | " + status if visible == 1 else "MenSo | Dashboard"
                 if visible >= len(_MENU) + 2 else f"MenSo | Dashboard | {project}")
        _draw(screen, title, rows, "j/k Move | Enter Select | / Search | v Sessions | p Projects | q Quit", palette)
        return 0

    if view.kind == "detail":
        memory = view.detail
        logical = ([str(memory["title"]), f"Created: {memory['created_at']}", "",
                    *str(memory["content"]).replace("\r\n", "\n").replace("\r", "\n").split("\n")]
                   if memory else [view.label])
        lines = [line for text in logical for line in _wrap_line(text, max(2, width - 1))]
        limit = max(0, len(lines) - visible)
        view.top = min(view.top, limit)
        _draw(screen, "Memory detail", lines[view.top:view.top + visible],
              view.notice or "j/k Scroll | c Copy | t Timeline | / Search | Esc Back", palette)
        return limit

    descriptions = {
        "recent": ("", "No recent memories.", "Could not read recent memories."),
        "search": ("", "No search results.", "Could not search memories."),
        "sessions": ("Sessions", "No sessions.", "Could not read sessions."),
        "session": ("Session detail", "No session memories.", "Could not read session memories."),
        "timeline": ("Timeline", "No timeline memories.", "Could not read timeline."),
    }
    heading, empty, failed = descriptions[view.kind]
    title = f"{heading} | Project: {project}" if heading else f"Project: {project}"
    prefix = []
    if view.label:
        if height < 4:
            title += f" | {view.label}"
        else:
            prefix.append(view.label)
    rows = view.rows(max(1, visible - len(prefix))) if view.items else [failed if view.items is None else empty]
    position = f"{view.selected + 1}/{len(view.items)} | " if view.items else ""
    _draw(screen, title, prefix + rows, view.notice or (
        f"{position}j/k Move | Enter Open | c Copy | t Timeline | / Search | Esc Back"
    ), palette)
    return 0


def _run(screen, projects: dict[str, Path], active: str | None, *, dashboard: bool = True) -> None:
    names = list(projects)
    palette = _palette()
    cursor = 0 if active is None and names else None

    def open_view(kind, label="", item=None):
        assert active is not None
        return _View(kind, _read_view(active, projects[active], kind, item), label)

    first = "dashboard" if dashboard else "recent"
    stack = [open_view(first)] if active else []
    while True:
        if cursor is not None:
            height, _ = screen.getmaxyx()
            visible = max(1, height - 2)
            start = max(0, cursor - visible + 1)
            options = [f"{'> ' if i == cursor else '  '}{name}"
                       for i, name in enumerate(names[start:start + visible], start)]
            _draw(screen, "Select a project", options, "j/k Move | Enter Select | Esc Cancel | q Quit", palette)
        elif active is None:
            _draw(screen, "No project selected" if names else "No projects enabled",
                  [] if names else ["Add projects to ~/.config/menso/tui-projects.json."],
                  "p Projects | q Quit" if names else "q Quit", palette)
        else:
            current = stack[-1]
            limit = _render(screen, active, current, palette)

        key = screen.getch()
        if key == -1 or key == ord("q"):
            return
        if cursor is not None:
            if key == 27:
                cursor = None
            elif key in _UP:
                cursor = max(0, cursor - 1)
            elif key in _DOWN:
                cursor = min(len(names) - 1, cursor + 1)
            elif key in _ENTER:
                if active != names[cursor]:
                    active = names[cursor]
                    stack = [open_view(first)]
                cursor = None
            continue
        if key == ord("p") and names:
            cursor = names.index(active) if active is not None else 0
            continue
        if active is None:
            continue
        current.notice = ""
        if key == 27 and len(stack) > 1:
            stack.pop()
        elif key == ord("h") and current.kind != "dashboard":
            stack = [open_view("dashboard")]
        elif key == ord("v") and current.kind != "sessions":
            stack.append(open_view("sessions"))
        elif key in _SEARCH or (current.kind == "dashboard" and key in _ENTER and current.selected == 1):
            query = _search_input(screen, active, palette)
            if query is not None:
                results = _View("search", _read_search(active, projects[active], query), f"Query: {query}")
                if current.kind == "search":
                    stack[-1] = results
                else:
                    stack.append(results)
        elif current.kind == "dashboard":
            if key in _ENTER:
                stack.append(open_view("recent" if current.selected == 0 else "sessions"))
            elif key in _UP + _DOWN:
                current.selected = min(len(_MENU) - 1, max(0, current.selected + (-1 if key in _UP else 1)))
        elif current.kind == "detail" or current.items:
            item = current.detail if current.kind == "detail" else current.items[current.selected]
            if key in _UP + _DOWN:
                delta = -1 if key in _UP else 1
                if current.kind == "detail":
                    current.top = min(limit, max(0, current.top + delta))
                else:
                    current.selected = min(len(current.items) - 1, max(0, current.selected + delta))
            elif key in _ENTER and current.kind == "sessions":
                # The session may not belong to this project anymore. Never
                # reuse its cached list summary in the newly opened view.
                stack.append(open_view("session", item=item["id"]))
            elif item and isinstance(item["id"], int):
                if key in _ENTER and current.kind != "detail":
                    stack.append(_detail(active, projects[active], item["id"]))
                elif key == ord("t"):
                    timeline = open_view("timeline", f"Anchor: #{item['id']}", item["id"])
                    timeline.selected = next((i for i, row in enumerate(timeline.items or [])
                                              if row["id"] == item["id"]), 0)
                    stack.append(timeline)
                elif key == ord("c"):
                    # Search results and timelines are snapshots; recheck ownership at copy time.
                    fresh = _detail(active, projects[active], item["id"]).detail
                    current.notice = (
                        "Copy sent to terminal."
                        if fresh and _copy_clipboard(str(fresh["content"])) else "Could not copy memory."
                    )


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

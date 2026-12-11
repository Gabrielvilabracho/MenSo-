"""Validate memory requests and apply the active session context."""

from copy import copy
from dataclasses import replace
from pathlib import Path

from .session import SessionContext, _require_text
from .storage import SQLiteStorage


class MemoryStore:
    """Bind a database path and session context before saving any observations."""

    def __init__(self, database_path: str | Path, context: SessionContext) -> None:
        self._storage = SQLiteStorage(database_path)
        self._context = context

    def for_session(self, session_id: str) -> "MemoryStore":
        """Create a request-local store with the same database, project and permissions."""
        store = copy(self)
        store._context = replace(self._context, session_id=session_id)
        return store

    def mem_save(self, title: str, content: str) -> int:
        _require_text(title, "title")
        _require_text(content, "content")
        return self._storage.save(self._context.project, self._context.session_id, title, content)

    def mem_update(
        self, id: int, title: str | None = None, content: str | None = None
    ) -> dict[str, int | bool]:
        """Correct a memory and keep its previous contents in the local database."""
        if type(id) is not int or not 1 <= id <= 2**63 - 1:
            raise ValueError("ID must be a positive SQLite integer")
        if title is None and content is None:
            raise ValueError("Provide a title or content")
        if title is not None:
            _require_text(title, "title")
        if content is not None:
            _require_text(content, "content")
        updated = self._storage.update_observation(
            self._context.project, self._context.session_id, id, title, content
        )
        return {"id": id, "updated": updated}

    def mem_history(
        self, id: int, before_version_id: int | None = None,
    ) -> dict[str, int | list[dict[str, int | str]]]:
        """Return a page of prior versions owned by the active project."""
        if not self._context.allow_memory_history:
            raise PermissionError("Memory history is not allowed")
        if (type(id) is not int or not 1 <= id <= 2**63 - 1 or
                (before_version_id is not None and
                 (type(before_version_id) is not int or not 1 <= before_version_id <= 2**63 - 1))):
            raise ValueError("Observation ID and version cursor must be positive SQLite integers")
        versions, cursor = self._storage.observation_history(self._context.project, id, before_version_id)
        if cursor is None:
            return {"versions": versions}
        return {"versions": versions, "next_before_version_id": cursor}

    def mem_session_summary(self, content: str) -> int:
        """Save the supplied summary without closing the active session."""
        _require_text(content, "content")
        return self._storage.save_session_summary(
            self._context.project, self._context.session_id, content
        )

    def mem_session_end(self) -> dict[str, str]:
        """Close the active session without changing its summary."""
        ended_at = self._storage.end_session(self._context.project, self._context.session_id)
        return {"session_id": self._context.session_id, "ended_at": ended_at}

    def record_user_prompt(self, message_id: str, content: str) -> int | None:
        """Store an opted-in message internally; return None if capture is disabled."""
        if not self._context.capture_user_prompts:
            return None
        _require_text(message_id, "message_id")
        _require_text(content, "content")
        return self._storage.record_user_prompt(
            self._context.project, self._context.session_id, message_id, content
        )

    def mem_get_observation(self, id: int) -> dict[str, int | str] | None:
        """Return the current memory, or None if it is not in the active project."""
        if type(id) is not int or not 1 <= id <= 2**63 - 1:
            raise ValueError("ID must be a positive SQLite integer")
        return self._storage.get_observation(self._context.project, id)

    def mem_search(self, query: str) -> list[dict[str, int | str]]:
        """Find literal matches across the current project's sessions without writing."""
        _require_text(query, "query")
        return self._storage.search(self._context.project, query)

    def mem_search_prompts(self, query: str) -> list[dict[str, int | str]]:
        """Return bounded previews of saved prompts for an authorized project."""
        if not self._context.allow_prompt_search:
            raise PermissionError("Prompt search is not allowed")
        _require_text(query, "query")
        if "\0" in query:
            raise ValueError("Prompt search query must not contain NUL")
        return self._storage.search_prompts(self._context.project, query)

    def mem_context(self) -> dict[str, list[dict[str, int | str | None]]]:
        """Return recent sessions and observations for the active project."""
        return self._storage.recent_context(self._context.project)

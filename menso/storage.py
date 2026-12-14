"""Store and retrieve MenSo records in SQLite."""

import json
import os
import select
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from .session import SessionClosedError, SessionProjectMismatch, _require_text


_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schema.sql"
_SQLITE_SHARED_FIRST = 0x40000002
_WAL_READ_GUARD = """
import fcntl
import sys

with open(sys.argv[1], "rb") as source:
    fcntl.lockf(source, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, int(sys.argv[2]))
    header = source.read(20)
    print("wal" if header[18:20] == bytes((2, 2)) else "rollback", flush=True)
    sys.stdin.buffer.read(1)
"""


class PromptSearchIndexUnavailable(RuntimeError):
    """The database has not initialized its prompt index."""


class ObservationNotEditable(ValueError):
    """The observation is absent, belongs to another project, or is protected."""


def _fts_literal(query: str) -> str:
    return '"' + query.replace('"', '""') + '"'


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _read_import_document(source: str | Path, project: str) -> list[tuple[str, str, str, str]]:
    try:
        document = json.loads(Path(source).read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object)
    except (ValueError, RecursionError):
        raise ValueError("Memory import must be valid UTF-8 JSON with unique keys") from None
    if (
        not isinstance(document, dict)
        or set(document) != {"format_version", "project", "memories"}
        or type(document["format_version"]) is not int
        or document["format_version"] != 1
        or not isinstance(document["project"], str)
        or not isinstance(document["memories"], list)
    ):
        raise ValueError("Invalid memory import v1 document")
    if document["project"] != project:
        raise ValueError("Import project does not match the destination project")

    fields = ("uuid", "title", "content", "created_at")
    seen = set()
    memories = []
    try:
        project.encode("utf-8")
        for row in document["memories"]:
            if not isinstance(row, dict) or set(row) != set(fields):
                raise ValueError("Invalid memory fields in import")
            if any(not isinstance(row[field], str) for field in fields):
                raise ValueError("Memory import fields must be strings")
            raw_uuid, title, content, created_at = (row[field] for field in fields)
            _require_text(title, "title")
            _require_text(content, "content")
            for value in (title, content, created_at):
                value.encode("utf-8")
            try:
                identity = str(UUID(raw_uuid))
            except ValueError:
                raise ValueError("Invalid memory UUID in import") from None
            if identity in seen:
                raise ValueError("Duplicate memory UUID in import")
            seen.add(identity)
            memories.append((identity, title, content, created_at))
    except UnicodeError:
        raise ValueError("Memory import contains invalid UTF-8 text") from None
    return memories


class SQLiteStorage:
    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path).resolve()

    @contextmanager
    def _open_read_only(self, *, immutable: bool = False) -> Iterator[sqlite3.Connection]:
        uri = self._database_path.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db

    @contextmanager
    def _hold_history_reader(self) -> Iterator[bool]:
        # SQLite needs an exclusive main-file lock to switch journal modes or
        # remove WAL sidecars. Keep the POSIX guard in a separate process:
        # closing any file descriptor in that process would release its lock.
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", _WAL_READ_GUARD,
             str(self._database_path), str(_SQLITE_SHARED_FIRST)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as guard:
            assert guard.stdin is not None and guard.stdout is not None
            try:
                ready, _, _ = select.select([guard.stdout], [], [], 5)
                mode = guard.stdout.readline() if ready else b""
                if mode not in (b"wal\n", b"rollback\n"):
                    raise OSError("Could not hold the history read lock")
                yield mode == b"wal\n"
            finally:
                guard.stdin.close()
                try:
                    guard.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    guard.kill()
                    guard.wait()

    @contextmanager
    def _open_history_read_only(self) -> Iterator[sqlite3.Connection]:
        with self._hold_history_reader() as wal_mode:
            if not wal_mode:
                with self._open_read_only() as db:
                    yield db
                return

            wal = self._database_path.with_name(self._database_path.name + "-wal")
            shm = self._database_path.with_name(self._database_path.name + "-shm")
            if wal.exists():
                if not shm.exists():
                    # Recovery would build a sidecar; immutable would skip committed WAL data.
                    raise sqlite3.OperationalError("WAL shared-memory file is unavailable")
                with self._open_read_only() as db:
                    yield db
                return

            # A checkpointed WAL database can be read without creating sidecars.
            # A new writer may still start a WAL; do not return a stale page.
            before = self._database_path.stat()
            with self._open_read_only(immutable=True) as db:
                yield db
            after = self._database_path.stat()
            if (wal.exists() or shm.exists() or
                    (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
                    (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise sqlite3.OperationalError("Database changed during history read")

    @contextmanager
    def _write_transaction(self, *, create: bool = True) -> Iterator[sqlite3.Connection]:
        if create:
            schema = _SCHEMA_PATH.read_text(encoding="utf-8")
            connection = sqlite3.connect(self._database_path)
        else:
            connection = sqlite3.connect(self._database_path.as_uri() + "?mode=rw", uri=True)
        with closing(connection) as db:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                if create:
                    # Begin inside executescript so it does not commit a pending transaction.
                    db.executescript("BEGIN IMMEDIATE;\n" + schema)
                else:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    @staticmethod
    def _ensure_ended_at(db: sqlite3.Connection) -> bool:
        # The column itself is the migration marker, checked under the write lock.
        columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        if not columns:
            return False
        if "ended_at" not in columns:
            db.execute("ALTER TABLE sessions ADD COLUMN ended_at TEXT")
        return True

    @staticmethod
    def _check_open_session(
        db: sqlite3.Connection, project: str, session_id: str, *, allow_missing: bool = False
    ) -> bool:
        session = db.execute(
            "SELECT project, ended_at FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if session is None and allow_missing:
            return False
        if session is None or session[0] != project:
            raise SessionProjectMismatch("Session ID belongs to another project")
        if session[1] is not None:
            raise SessionClosedError("The session is closed.")
        return True

    @contextmanager
    def _write_session(
        self, project: str, session_id: str, *, prompt_capture: bool = False
    ) -> Iterator[sqlite3.Connection]:
        with self._write_transaction() as db:
            self._ensure_ended_at(db)
            session_insert = db.execute(
                "INSERT INTO sessions (id, project) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                (session_id, project),
            )
            self._check_open_session(db, project, session_id)
            if prompt_capture and session_insert.rowcount == 1:
                db.execute(
                    "INSERT INTO prompt_only_sessions (session_id) VALUES (?)", (session_id,)
                )
            elif not prompt_capture:
                db.execute("DELETE FROM prompt_only_sessions WHERE session_id = ?", (session_id,))
            self._backfill_prompt_index(db)
            yield db

    @staticmethod
    def _backfill_prompt_index(db: sqlite3.Connection) -> None:
        # The enclosing write transaction covers the rebuild and its completion marker.
        migration = ("prompts_fts_backfill",)
        if db.execute(
            "SELECT 1 FROM menso_schema_migrations WHERE name = ?", migration
        ).fetchone() is None:
            db.execute("INSERT INTO prompts_fts(prompts_fts) VALUES ('rebuild')")
            db.execute("INSERT INTO menso_schema_migrations (name) VALUES (?)", migration)

    @staticmethod
    def _ensure_observation_history(db: sqlite3.Connection) -> bool:
        # Column presence marks the one-time classification, under the write lock.
        columns = {row[1] for row in db.execute("PRAGMA table_info(observations)")}
        if not columns:
            return False
        if "kind" not in columns:
            db.execute("""
                ALTER TABLE observations ADD COLUMN kind TEXT NOT NULL DEFAULT 'memory'
                CHECK (kind IN ('memory', 'session_summary', 'ambiguous'))
            """)
            db.execute("""
                UPDATE observations SET kind = 'ambiguous'
                WHERE EXISTS (
                    SELECT 1 FROM sessions
                    WHERE sessions.id = observations.session_id
                      AND observations.title COLLATE BINARY = 'Session summary: ' || sessions.project
                )
            """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS observation_versions (
                id INTEGER PRIMARY KEY,
                observation_id INTEGER NOT NULL REFERENCES observations(id),
                editor_session_id TEXT NOT NULL REFERENCES sessions(id),
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                edited_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        return True

    @staticmethod
    def _assign_observation_uuid(
        db: sqlite3.Connection, observation_id: int, *, portable_uuid: str | None = None,
    ) -> None:
        cursor = db.execute(
            "INSERT INTO observation_uuids (observation_id, uuid) VALUES (?, ?)",
            (observation_id, str(uuid4()) if portable_uuid is None else portable_uuid),
        )
        if portable_uuid is not None and cursor.rowcount != 1:
            raise sqlite3.IntegrityError("Memory UUID was not inserted")

    @classmethod
    def _backfill_observation_uuids(cls, db: sqlite3.Connection) -> None:
        if not cls._ensure_observation_history(db):
            raise sqlite3.OperationalError("Cannot migrate UUIDs without MenSo observations")
        # Keep the new UUIDs separate: a backfill need not update observations or FTS.
        db.execute("""
            CREATE TABLE IF NOT EXISTS observation_uuids (
                observation_id INTEGER PRIMARY KEY REFERENCES observations(id) ON DELETE CASCADE,
                uuid TEXT NOT NULL UNIQUE
            )
        """)
        missing = db.execute("""
            SELECT o.id FROM observations AS o
            WHERE o.kind = 'memory' AND NOT EXISTS (
                SELECT 1 FROM observation_uuids AS u WHERE u.observation_id = o.id
            )
            ORDER BY o.id
        """).fetchall()
        for (observation_id,) in missing:
            cls._assign_observation_uuid(db, observation_id)

    def migrate_observation_uuids(self) -> None:
        """Backfill portable identities in an existing database, in one transaction."""
        with self._write_transaction(create=False) as db:
            self._backfill_observation_uuids(db)

    @staticmethod
    def _insert_observation(
        db: sqlite3.Connection, session_id: str, title: str, content: str, *,
        kind: str, created_at: str | None = None,
    ) -> int:
        if created_at is None:
            cursor = db.execute(
                "INSERT INTO observations (session_id, title, content, kind) VALUES (?, ?, ?, ?)",
                (session_id, title, content, kind),
            )
        else:
            cursor = db.execute(
                "INSERT INTO observations (session_id, title, content, kind, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, title, content, kind, created_at),
            )
        if created_at is not None and (cursor.rowcount != 1 or cursor.lastrowid is None):
            raise sqlite3.IntegrityError("Observation was not inserted")
        return cursor.lastrowid

    def save(self, project: str, session_id: str, title: str, content: str) -> int:
        with self._write_session(project, session_id) as db:
            # This table is only created in the same transaction as a complete backfill.
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'observation_uuids'"
            ).fetchone() is None:
                self._backfill_observation_uuids(db)
            observation_id = self._insert_observation(db, session_id, title, content, kind="memory")
            self._assign_observation_uuid(db, observation_id)
        return observation_id

    def update_observation(
        self, project: str, editor_id: str, observation_id: int,
        title: str | None, content: str | None,
    ) -> bool:
        unavailable = "The observation is not editable in the active project."
        if not self._database_path.exists():
            raise ObservationNotEditable(unavailable)
        with self._write_transaction(create=False) as db:
            if not self._ensure_ended_at(db) or not self._ensure_observation_history(db):
                raise ObservationNotEditable(unavailable)
            editor_exists = self._check_open_session(db, project, editor_id, allow_missing=True)
            previous = db.execute("""
                SELECT o.title, o.content
                FROM observations AS o JOIN sessions AS s ON s.id = o.session_id
                WHERE o.id = ? AND s.project = ? AND o.kind = 'memory'
            """, (observation_id, project)).fetchone()
            if previous is None:
                raise ObservationNotEditable(unavailable)
            updated = (previous[0] if title is None else title, previous[1] if content is None else content)
            if updated == previous:
                db.rollback()  # A no-op must not even persist a lazy migration.
                return False
            if not editor_exists:
                db.execute("INSERT INTO sessions (id, project) VALUES (?, ?)", (editor_id, project))
            version = db.execute("""
                INSERT INTO observation_versions (observation_id, editor_session_id, title, content)
                VALUES (?, ?, ?, ?)
            """, (observation_id, editor_id, *previous))
            if version.rowcount != 1:
                raise sqlite3.IntegrityError("Observation version was not recorded")
            observation = db.execute(
                "UPDATE observations SET title = ?, content = ? WHERE id = ?", (*updated, observation_id)
            )
            if observation.rowcount != 1:
                raise sqlite3.IntegrityError("Observation correction was not recorded")
            return True

    def save_session_summary(self, project: str, session_id: str, content: str) -> int:
        with self._write_session(project, session_id) as db:
            self._ensure_observation_history(db)
            observation_id = self._insert_observation(
                db, session_id, f"Session summary: {project}", content, kind="session_summary"
            )
            updated = db.execute(
                "UPDATE sessions SET summary = ? WHERE id = ? AND project = ?",
                (content, session_id, project),
            )
            if updated.rowcount != 1:
                raise sqlite3.IntegrityError("Session summary was not updated")
        return observation_id

    def end_session(self, project: str, session_id: str) -> str:
        unavailable = "The session is not available for the active project."
        if not self._database_path.exists():
            raise SessionProjectMismatch(unavailable)
        with self._write_transaction(create=False) as db:
            if not self._ensure_ended_at(db):
                raise SessionProjectMismatch(unavailable)
            parameters = (session_id, project)
            row = db.execute(
                "SELECT ended_at FROM sessions WHERE id = ? AND project = ?", parameters
            ).fetchone()
            if row is None:
                raise SessionProjectMismatch(unavailable)
            if row[0] is not None:
                return row[0]
            db.execute(
                "UPDATE sessions SET ended_at = CURRENT_TIMESTAMP WHERE id = ? AND project = ?",
                parameters,
            )
            updated = db.execute(
                "SELECT ended_at FROM sessions WHERE id = ? AND project = ?", parameters
            ).fetchone()
            if updated is None or updated[0] is None:
                raise sqlite3.IntegrityError("Session closure was not recorded")
            return updated[0]

    def record_user_prompt(self, project: str, session_id: str, message_id: str, content: str) -> int:
        try:
            with self._write_session(project, session_id, prompt_capture=True) as db:
                existing = db.execute(
                    "SELECT id, content = ? FROM user_prompts WHERE session_id = ? AND message_id = ?",
                    (content, session_id, message_id),
                ).fetchone()
                if existing is not None:
                    prompt_id, matches = existing
                    if not matches:
                        raise ValueError("Message ID is already associated with different content")
                else:
                    inserted = db.execute(
                        "INSERT INTO user_prompts (session_id, message_id, content) VALUES (?, ?, ?)",
                        (session_id, message_id, content),
                    )
                    prompt_id = inserted.lastrowid
                    if inserted.rowcount != 1 or prompt_id is None:
                        raise sqlite3.IntegrityError("User prompt was not inserted")
        except (sqlite3.Error, UnicodeError):
            # Do not expose text from database errors on this path.
            raise sqlite3.Error("Could not record the user prompt") from None
        return prompt_id

    def get_observation(self, project: str, observation_id: int) -> dict[str, int | str] | None:
        if not self._database_path.exists():
            return None

        try:
            # Use the same sidecar-safe read path as observation history.
            with self._open_history_read_only() as db:
                row = db.execute("""
                    SELECT o.id, o.title, o.content, o.created_at
                    FROM observations AS o
                    JOIN sessions AS s ON s.id = o.session_id
                    WHERE o.id = ? AND s.project = ?
                """, (observation_id, project)).fetchone()
        except (sqlite3.Error, UnicodeError, OSError):
            raise sqlite3.Error("Could not read the memory") from None
        return dict(row) if row is not None else None

    def _project_export_rows(self, project: str) -> list[dict[str, str]]:
        missing_uuid = "Project memories are missing portable UUIDs; migrate the source explicitly."
        try:
            with self._open_history_read_only() as db:
                # Schema checks and all exported rows must share the same snapshot.
                db.execute("BEGIN")
                columns = {row[1] for row in db.execute("PRAGMA table_info(observations)")}
                if "kind" not in columns:
                    if not columns:
                        raise sqlite3.OperationalError("Missing MenSo observations")
                    if db.execute("""
                        SELECT 1 FROM observations AS o JOIN sessions AS s ON s.id = o.session_id
                        WHERE s.project = ? LIMIT 1
                    """, (project,)).fetchone() is not None:
                        raise ValueError(missing_uuid)
                    return []
                has_uuids = db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'observation_uuids'"
                ).fetchone() is not None
                uuid_column = "u.uuid" if has_uuids else "NULL"
                uuid_join = "LEFT JOIN observation_uuids AS u ON u.observation_id = o.id" if has_uuids else ""
                rows = db.execute(f"""
                    SELECT {uuid_column} AS uuid, o.title, o.content, o.created_at
                    FROM observations AS o
                    JOIN sessions AS s ON s.id = o.session_id
                    {uuid_join}
                    WHERE s.project = ? AND o.kind = 'memory'
                    ORDER BY o.id
                """, (project,)).fetchall()
                if any(not row["uuid"] for row in rows):
                    raise ValueError(missing_uuid)
                return [dict(row) for row in rows]
        except (sqlite3.Error, UnicodeError, OSError):
            raise sqlite3.Error("Could not read the MenSo source database for export") from None

    def export_project_memories(self, project: str, destination: str | Path) -> None:
        """Publish a private JSON export without changing the source or replacing a file."""
        _require_text(project, "project")
        if not self._database_path.exists():
            raise FileNotFoundError("MenSo source database does not exist")

        target = Path(destination)
        target = target.parent.resolve() / target.name
        if target.parent == self._database_path.parent and target.name in {
            self._database_path.name + suffix for suffix in ("-wal", "-shm", "-journal")
        }:
            raise ValueError("An export cannot use a source database sidecar path")
        document = {"format_version": 1, "project": project, "memories": self._project_export_rows(project)}

        staged = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=target.parent, prefix=".menso-export-", delete=False
            ) as output:
                staged = Path(output.name)
                fd = output.fileno()
                if sys.platform == "darwin":
                    # Mode bits do not mask inherited macOS ACL grants. Strip the ACL
                    # through the open descriptor before writing any private text.
                    try:
                        subprocess.run(
                            ["/bin/chmod", "-N", f"/dev/fd/{fd}"],
                            pass_fds=(fd,), capture_output=True, check=True,
                        )
                    except (OSError, subprocess.CalledProcessError):
                        raise OSError("Could not remove inherited access from the export") from None
                os.fchmod(fd, 0o600)
                json.dump(document, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            # A same-directory hard link publishes a complete file or fails if the name exists,
            # including when the destination is a dangling symlink.
            os.link(staged, target, follow_symlinks=False)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def import_project_memories(self, source: str | Path, project: str) -> dict[str, int]:
        """Import a validated v1 snapshot into an existing, UUID-migrated database."""
        _require_text(project, "project")
        memories = _read_import_document(source, project)
        if not self._database_path.exists():
            raise FileNotFoundError("MenSo destination database does not exist")

        with self._write_transaction(create=False) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'observation_uuids'"
            ).fetchone() is None:
                raise ValueError("MenSo destination database requires the UUID migration before importing")
            pending = []
            for identity, title, content, created_at in memories:
                # Read only an equality flag, never the existing (potentially foreign) text.
                existing = db.execute("""
                    SELECT s.project = ? AND o.kind = 'memory' AND o.title = ?
                        AND o.content = ? AND o.created_at = ?
                    FROM observation_uuids AS u
                    LEFT JOIN observations AS o ON o.id = u.observation_id
                    LEFT JOIN sessions AS s ON s.id = o.session_id
                    WHERE u.uuid = ?
                """, (project, title, content, created_at, identity)).fetchone()
                if existing is None:
                    pending.append((identity, title, content, created_at))
                elif not existing[0]:
                    raise ValueError("Memory UUID conflict; no memories were imported")

            if pending:
                session_id = f"import:{uuid4()}"
                session = db.execute(
                    "INSERT INTO sessions (id, project) VALUES (?, ?)", (session_id, project)
                )
                if session.rowcount != 1:
                    raise sqlite3.IntegrityError("Import session was not inserted")
                for identity, title, content, created_at in pending:
                    observation_id = self._insert_observation(
                        db, session_id, title, content, kind="memory", created_at=created_at,
                    )
                    self._assign_observation_uuid(db, observation_id, portable_uuid=identity)
        return {"inserted": len(pending), "skipped": len(memories) - len(pending)}

    def search(self, project: str, query: str, *, guarded: bool = False) -> list[dict[str, int | str]]:
        if not self._database_path.exists():
            return []

        if len(query) >= 3:
            sql = """
                SELECT o.id, o.title, o.content, o.created_at
                FROM observations_fts
                JOIN observations AS o ON o.id = observations_fts.rowid
                JOIN sessions AS s ON s.id = o.session_id
                WHERE observations_fts MATCH ? AND s.project = ?
                ORDER BY bm25(observations_fts), o.id
            """
            parameters = (_fts_literal(query), project)
        else:
            sql = """
                SELECT o.id, o.title, o.content, o.created_at
                FROM observations AS o
                JOIN sessions AS s ON s.id = o.session_id
                WHERE s.project = ?
                  AND (instr(o.title, ?) > 0 OR instr(o.content, ?) > 0)
                ORDER BY o.id
            """
            parameters = (project, query, query)

        opener = self._open_history_read_only if guarded else self._open_read_only
        with opener() as db:
            return [dict(row) for row in db.execute(sql, parameters)]

    def tui_rows(self, project: str, view: str, key: str | int | None = None) -> list[dict]:
        """Read a terminal view from a project-scoped, sidecar-safe snapshot."""
        if not self._database_path.exists():
            return []
        with self._open_history_read_only() as db:
            db.execute("BEGIN")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            can_close = any(row[1] == "ended_at" for row in db.execute("PRAGMA table_info(sessions)"))
            active = "s.ended_at IS NULL" if can_close else "0"
            visible = ("AND NOT EXISTS (SELECT 1 FROM prompt_only_sessions p WHERE p.session_id = s.id)"
                       if "prompt_only_sessions" in tables else "")
            if view == "dashboard":
                sources = {
                    "sessions": f"FROM sessions s WHERE s.project = ? {visible}",
                    "memories": "FROM observations o JOIN sessions s ON s.id = o.session_id WHERE s.project = ?",
                    "prompts": "FROM user_prompts p JOIN sessions s ON s.id = p.session_id WHERE s.project = ?",
                }
                return [{name: db.execute("SELECT count(*) " + source, (project,)).fetchone()[0]
                         if name != "prompts" or "user_prompts" in tables else 0
                         for name, source in sources.items()}]
            if view == "sessions":
                return [dict(row) for row in db.execute(f"""
                    SELECT s.id, s.started_at, s.summary, {active} AS active
                    FROM sessions s WHERE s.project = ? {visible}
                    ORDER BY active DESC, s.started_at DESC, s.id DESC
                """, (project,))]
            select = f"""
                SELECT o.id, o.title, o.content, o.created_at, {active} AS active
                FROM observations o JOIN sessions s ON s.id = o.session_id
                WHERE s.project = ?
            """
            if view == "session":
                allowed = db.execute(f"SELECT 1 FROM sessions s WHERE s.project = ? AND s.id = ? {visible}",
                                     (project, key)).fetchone()
                if not allowed:
                    return []
                query = select + " AND s.id = ? ORDER BY o.created_at, o.id"
                return [dict(row) for row in db.execute(query, (project, key))]
            if view == "timeline":
                anchor = db.execute(select + " AND o.id = ?", (project, key)).fetchone()
                if anchor is None:
                    return []
                values = (project, anchor["created_at"], anchor["id"])
                before = db.execute(select + " AND (o.created_at, o.id) < (?, ?) "
                                    "ORDER BY o.created_at DESC, o.id DESC LIMIT 10", values).fetchall()
                after = db.execute(select + " AND (o.created_at, o.id) > (?, ?) "
                                   "ORDER BY o.created_at, o.id LIMIT 10", values).fetchall()
                return [dict(row) for row in (*reversed(before), anchor, *after)]
            if view == "recent":
                return [dict(row) for row in db.execute(
                    select + " ORDER BY active DESC, o.created_at DESC, o.id DESC", (project,)
                )]
            raise ValueError(f"Unknown terminal view: {view}")

    def observation_history(
        self, project: str, observation_id: int, before_version_id: int | None,
    ) -> tuple[list[dict[str, int | str]], int | None]:
        if not self._database_path.exists():
            return [], None
        page_size = 5
        cursor_filter = "AND v.id < ?" if before_version_id is not None else ""
        parameters = (observation_id, project)
        if before_version_id is not None:
            parameters += (before_version_id,)
        try:
            with self._open_history_read_only() as db:
                # Check the schema and read the page from the same snapshot.
                db.execute("BEGIN")
                if db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'observation_versions'"
                ).fetchone() is None:
                    return [], None
                rows = db.execute(f"""
                    SELECT v.id AS version_id, v.title, v.content, v.edited_at
                    FROM observation_versions AS v
                    JOIN observations AS o ON o.id = v.observation_id
                    JOIN sessions AS s ON s.id = o.session_id
                    WHERE o.id = ? AND s.project = ? {cursor_filter}
                    ORDER BY v.id DESC
                    LIMIT ?
                """, (*parameters, page_size + 1)).fetchall()
        except (sqlite3.Error, UnicodeError, OSError):
            raise sqlite3.Error("Could not read the memory history") from None
        cursor = rows[page_size - 1]["version_id"] if len(rows) > page_size else None
        return [dict(row) for row in rows[:page_size]], cursor

    def search_prompts(self, project: str, query: str) -> list[dict[str, int | str]]:
        if not self._database_path.exists():
            return []

        if len(query) >= 3:
            sql = """
                SELECT p.id, p.session_id, p.created_at, substr(p.content, 1, 200) AS preview
                FROM prompts_fts
                JOIN user_prompts AS p ON p.id = prompts_fts.rowid
                JOIN sessions AS s ON s.id = p.session_id
                WHERE prompts_fts MATCH ? AND s.project = ?
                ORDER BY bm25(prompts_fts), p.id
                LIMIT 10
            """
            parameters = (_fts_literal(query), project)
        else:
            sql = """
                SELECT p.id, p.session_id, p.created_at, substr(p.content, 1, 200) AS preview
                FROM user_prompts AS p
                JOIN sessions AS s ON s.id = p.session_id
                WHERE s.project = ? AND instr(p.content, ?) > 0
                ORDER BY p.id
                LIMIT 10
            """
            parameters = (project, query)

        try:
            with self._open_read_only() as db:
                db.execute("BEGIN")
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'prompts_fts'"
                ).fetchone() is None:
                    raise PromptSearchIndexUnavailable(
                        "Prompt search index is unavailable. Initialize it with a normal MenSo write."
                    )
                return [dict(row) for row in db.execute(sql, parameters)]
        except (sqlite3.Error, UnicodeError):
            raise sqlite3.Error("Could not search saved prompts") from None

    def recent_context(self, project: str) -> dict[str, list[dict[str, int | str | None]]]:
        if not self._database_path.exists():
            return {"sessions": [], "observations": []}

        with self._open_read_only() as db:
            # Keep schema detection and both lists in the same read snapshot.
            db.execute("BEGIN")
            has_prompt_markers = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'prompt_only_sessions'"
            ).fetchone()
            # Legacy databases have no marker table and all their sessions remain visible.
            visibility_filter = (
                "AND NOT EXISTS (SELECT 1 FROM prompt_only_sessions AS p WHERE p.session_id = sessions.id)"
                if has_prompt_markers else ""
            )
            sessions = db.execute(
                f"""
                SELECT id, started_at, summary
                FROM sessions
                WHERE project = ? {visibility_filter}
                ORDER BY started_at DESC, id DESC
                LIMIT ?
                """,
                (project, 5),
            ).fetchall()
            observations = db.execute(
                """
                SELECT o.id, o.session_id, o.title, o.content, o.created_at
                FROM observations AS o
                JOIN sessions AS s ON s.id = o.session_id
                WHERE s.project = ?
                ORDER BY o.created_at DESC, o.id DESC
                LIMIT ?
                """,
                (project, 10),
            ).fetchall()
        return {
            "sessions": [dict(row) for row in sessions],
            "observations": [dict(row) for row in observations],
        }

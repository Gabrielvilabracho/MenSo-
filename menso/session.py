"""Resolve the project and session identity for MenSo."""

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4


class ProjectResolutionError(ValueError):
    """A local project could not be resolved."""


class SessionProjectMismatch(ValueError):
    """The session is unavailable to the active project."""


class SessionClosedError(RuntimeError):
    """A closed session cannot receive new data."""


def _require_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _configured_project(directory: Path) -> str | None:
    for ancestor in (directory, *directory.parents):
        config = ancestor / ".menso" / "config.json"
        try:
            data = json.loads(config.read_text(encoding="utf-8"))
            project = data.get("project") if isinstance(data, dict) else None
            _require_text(project, "project")
            return project
        except FileNotFoundError as exc:
            if config.is_symlink():
                raise ProjectResolutionError(f"Invalid MenSo configuration: {config}") from exc
        except (OSError, ValueError) as exc:
            raise ProjectResolutionError(f"Invalid MenSo configuration: {config}") from exc
        if (ancestor / ".git").exists():
            break
    return None


def _local_project(directory: Path) -> str:
    if not directory.is_dir():
        raise ProjectResolutionError(f"Not a project directory: {directory}")
    configured = _configured_project(directory)
    if configured is not None:
        return configured
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ProjectResolutionError(f"Cannot identify a MenSo project from {directory}") from exc
    project = Path(result.stdout.rstrip("\n")).name
    if not project.strip():
        raise ProjectResolutionError(f"Cannot identify a MenSo project from {directory}")
    return project


@dataclass(frozen=True)
class SessionContext:
    project: str
    session_id: str
    capture_user_prompts: bool = field(default=False, kw_only=True)
    allow_prompt_search: bool = field(default=False, kw_only=True)
    allow_memory_history: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        _require_text(self.project, "project")
        _require_text(self.session_id, "session_id")
        if not isinstance(self.capture_user_prompts, bool):
            raise ValueError("capture_user_prompts must be a boolean")
        if not isinstance(self.allow_prompt_search, bool):
            raise ValueError("allow_prompt_search must be a boolean")
        if not isinstance(self.allow_memory_history, bool):
            raise ValueError("allow_memory_history must be a boolean")

    @classmethod
    def open_local(
        cls, directory: str | Path, *, conversation_id: str | None = None,
        capture_user_prompts: bool = False,
        allow_prompt_search: bool = False,
        allow_memory_history: bool = False,
    ) -> "SessionContext":
        project = _local_project(Path(directory).resolve())
        return cls(
            project,
            str(uuid4()) if conversation_id is None else conversation_id,
            capture_user_prompts=capture_user_prompts,
            allow_prompt_search=allow_prompt_search,
            allow_memory_history=allow_memory_history,
        )

    @classmethod
    def open_remote(
        cls, project: str, *, conversation_id: str | None = None,
        capture_user_prompts: bool = False,
    ) -> "SessionContext":
        """Use a project already validated by the caller, without consulting the server directory."""
        return cls(
            project,
            str(uuid4()) if conversation_id is None else conversation_id,
            capture_user_prompts=capture_user_prompts,
        )

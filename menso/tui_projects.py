"""Load projects enabled for TUI reads without opening databases or sessions."""

import errno
import json
import os
import stat
from pathlib import Path

from .session import ProjectResolutionError, _local_project


_CONFIG_NAME = "tui-projects.json"


class TuiProjectsError(ValueError):
    """The private TUI project configuration is missing or invalid."""


def _unique_entries(pairs: list[tuple[str, object]]) -> dict[str, object]:
    entries = {}
    for key, value in pairs:
        if key in entries:
            raise TuiProjectsError(f"Duplicate project key in {_CONFIG_NAME}")
        entries[key] = value
    return entries


def _read_projects(config: Path) -> dict[str, Path]:
    try:
        # Refuse symlinks at open time and avoid blocking on a FIFO before fstat.
        fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise TuiProjectsError(f"Missing TUI project configuration: {config}") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise TuiProjectsError(f"{_CONFIG_NAME} must not be a symbolic link") from None
        raise TuiProjectsError(f"Cannot open TUI project configuration: {config}") from None

    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise TuiProjectsError(f"{_CONFIG_NAME} must be a regular file")
        if metadata.st_uid != os.geteuid():
            raise TuiProjectsError(f"{_CONFIG_NAME} must be owned by the current user")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise TuiProjectsError(f"{_CONFIG_NAME} must have permissions 0600")

        with open(fd, encoding="utf-8", closefd=False) as source:
            entries = json.load(source, object_pairs_hook=_unique_entries)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise TuiProjectsError(f"{_CONFIG_NAME} must contain valid UTF-8 JSON") from None
    except OSError:
        raise TuiProjectsError(f"Cannot read TUI project configuration: {config}") from None
    finally:
        os.close(fd)

    if not isinstance(entries, dict):
        raise TuiProjectsError(f"{_CONFIG_NAME} must contain a JSON object")
    projects = {}
    for project, path in entries.items():
        if not project.strip() or "\0" in project:
            raise TuiProjectsError(f"{_CONFIG_NAME} requires non-empty project keys without NUL")
        if not isinstance(path, str) or "\0" in path or not Path(path).is_absolute():
            raise TuiProjectsError(f"{_CONFIG_NAME} requires absolute SQLite paths")
        projects[project] = Path(path)
    return projects


def load_tui_projects(directory: str | Path) -> tuple[dict[str, Path], str | None]:
    """Return enabled projects and the detected key if enabled, otherwise None."""
    projects = _read_projects(Path.home() / ".config" / "menso" / _CONFIG_NAME)
    try:
        detected = _local_project(Path(directory).resolve())
    except (ProjectResolutionError, OSError, RuntimeError, UnicodeError):
        return projects, None
    return projects, detected if detected in projects else None

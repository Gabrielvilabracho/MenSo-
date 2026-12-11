"""Private stdin bridge for the trusted, local OpenCode plugin."""

import json
import os
from pathlib import Path
import re
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from menso import MemoryStore, SessionContext, SessionProjectMismatch
from menso.opencode_ids import is_opencode_session_id


def authorization(directory: str, config_name: str) -> tuple[Path, str] | None:
    root = Path(directory)
    if not root.is_absolute() or str(root.resolve(strict=True)) != directory or not root.is_dir():
        return None

    config = Path.home() / ".config" / "menso" / config_name
    try:
        resolved = config.resolve(strict=True)
    except FileNotFoundError:
        return None
    if config != resolved or resolved.is_relative_to(root):
        return None
    metadata = resolved.stat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
        return None
    entries = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(entries, dict) or not isinstance(entry := entries.get(directory), dict):
        return None
    if set(entry) != {"database", "project"}:
        return None
    database = Path(entry["database"])
    project = entry["project"]
    if (not database.is_absolute() or str(database.resolve()) != entry["database"] or
            database.is_relative_to(root) or
            not isinstance(project, str) or not project.strip() or "\0" in project):
        return None
    return database, project


def main() -> int:
    mode, = sys.argv[1:]
    request = json.load(sys.stdin.buffer)
    if mode not in {"check", "record", "close"}:
        return 1
    closing = mode == "close"
    if closing and (set(request) != {"directory", "sessionID"} or not is_opencode_session_id(request["sessionID"])):
        return 1
    target = authorization(request["directory"], "opencode-close.json" if closing else "opencode-capture.json")
    if target is None:
        return 2
    if mode == "check":
        return 0

    database, project = target
    if closing:
        store = MemoryStore(database, SessionContext(project, request["sessionID"]))
        try:
            receipt = store.mem_session_end()
        except SessionProjectMismatch:
            return 3
        print(json.dumps(receipt))
        return 0

    session_id, inbox_id, text = (request[key] for key in ("sessionID", "inboxID", "text"))
    if (not is_opencode_session_id(session_id) or
            not re.fullmatch(r"msg_[0-9a-f]{12}[0-9A-Za-z]{14}", inbox_id) or
            not isinstance(text, str) or not text.strip()):
        return 1
    context = SessionContext(project, session_id, capture_user_prompts=True)
    MemoryStore(database, context).record_user_prompt(inbox_id, text)
    return 0


if __name__ == "__main__":
    try:
        result = main()
    except Exception:
        result = 1
    sys.exit(result)

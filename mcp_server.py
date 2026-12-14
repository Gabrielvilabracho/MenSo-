"""Expose MenSo's memory tools over local MCP transports."""

import argparse
import asyncio
import hashlib
import hmac
import logging
import os
import re
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from menso import MemoryStore, ProjectResolutionError, SessionClosedError, SessionContext, SessionProjectMismatch
from menso.opencode_ids import is_opencode_session_id
from menso.storage import ObservationNotEditable, PromptSearchIndexUnavailable


_LOOPBACK = "127.0.0.1"
_PROMPT_SEARCH_FLAG = "--allow-prompt-search"
_MEMORY_HISTORY_FLAG = "--allow-memory-history"
_OPENCODE_BIND_FLAG = "--bind-opencode-session"
_OPENCODE_SESSION_META = "ai.opencode/sessionID"
_HTTP_AUTH_FLAG = "--http-auth-verifier"
_HTTP_CHAT_FLAG = "--http-bind-opencode-chat"
_BEARER = re.compile(rb"Bearer +([A-Za-z0-9._~+/-]+=*)", re.IGNORECASE)


class _StartupParser(argparse.ArgumentParser):
    def _get_option_tuples(self, option_string):
        # Exact spellings bypass prefix matching. Preserve the existing option prefixes.
        return [
            match for match in super()._get_option_tuples(option_string)
            if match[1] not in (
                _PROMPT_SEARCH_FLAG, _MEMORY_HISTORY_FLAG, _OPENCODE_BIND_FLAG, _HTTP_AUTH_FLAG, _HTTP_CHAT_FLAG
            )
        ]

    def format_usage(self) -> str:
        # Keep legacy error diagnostics stable while --help lists the opt-ins.
        formatter = self._get_formatter()
        actions = [
            action for action in self._actions
            if not any(flag in action.option_strings
                       for flag in (_OPENCODE_BIND_FLAG, _MEMORY_HISTORY_FLAG, _HTTP_AUTH_FLAG, _HTTP_CHAT_FLAG))
        ]
        formatter.add_usage(self.usage, actions, self._mutually_exclusive_groups)
        return formatter.format_help()


def _tool(name: str, description: str, *fields: str) -> types.Tool:
    return types.Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": {field: {"type": "string"} for field in fields},
            "required": list(fields),
            "additionalProperties": False,
        },
    )


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        isError=True,
        content=[types.TextContent(type="text", text=message)],
    )


def _http_chat_session_id(project: str, chat_id: str) -> str:
    # The validated chat ID is ASCII and never contains a NUL; the last NUL separates the two inputs.
    digest = hashlib.sha256(project.encode("utf-8") + b"\0" + chat_id.encode("ascii")).hexdigest()
    return f"http-opencode-v1:{digest}"


def _build_server(
    store: MemoryStore, *, allow_prompt_search: bool = False, bind_opencode_session: bool = False,
    allow_memory_history: bool = False, http_chat_project: str | None = None,
) -> Server:
    server = Server("menso-memory")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        tools = [
            _tool("mem_save", "Save an observation in the active session.", "title", "content"),
            _tool("mem_search", "Find observations in the active project.", "query"),
            _tool("mem_context", "Get recent sessions and observations in the active project."),
            _tool("mem_session_summary", "Save a supplied summary without closing the active session.", "content"),
        ]
        if allow_prompt_search:
            tools.append(_tool("mem_search_prompts", "Search saved message previews in the active project.", "query"))
        if allow_memory_history:
            tools.append(types.Tool(
                name="mem_history",
                description="Read up to five prior versions of one memory by ID, without restoring them.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer", "minimum": 1},
                        "before_version_id": {"type": ["integer", "null"], "minimum": 1},
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
            ))
        if bind_opencode_session:
            tools.append(_tool("mem_session_end", "Explicitly close the active OpenCode session without changing its summary."))
            tools.append(types.Tool(
                name="mem_update",
                description="Correct an existing memory by ID, preserving its previous version.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer", "minimum": 1},
                        "title": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["id"],
                    "anyOf": [{"required": ["title"]}, {"required": ["content"]}],
                    "additionalProperties": False,
                },
            ))
        return tools

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any] | types.CallToolResult:
        try:
            write_store = store
            http_chat_write = http_chat_project is not None and name in ("mem_save", "mem_session_summary")
            stdio_bound_write = bind_opencode_session and name in (
                "mem_save", "mem_session_summary", "mem_session_end", "mem_update",
            )
            if http_chat_write or stdio_bound_write:
                meta = server.request_context.meta
                extras = meta.model_extra if meta is not None else None
                session_id = (extras or {}).get(_OPENCODE_SESSION_META)
                if not is_opencode_session_id(session_id):
                    return _error("This tool requires a valid OpenCode session ID in MCP request metadata.")
                if http_chat_write and http_chat_project is not None:
                    session_id = _http_chat_session_id(http_chat_project, session_id)
                write_store = store.for_session(session_id)
            if name == "mem_save":
                return {"id": write_store.mem_save(arguments["title"], arguments["content"])}
            if name == "mem_search":
                return {"observations": store.mem_search(arguments["query"])}
            if name == "mem_context":
                return store.mem_context()
            if name == "mem_session_summary":
                return {"id": write_store.mem_session_summary(arguments["content"])}
            if name == "mem_session_end" and bind_opencode_session:
                return write_store.mem_session_end()
            if name == "mem_update" and bind_opencode_session:
                return write_store.mem_update(arguments["id"], arguments.get("title"), arguments.get("content"))
            if name == "mem_search_prompts" and allow_prompt_search:
                return {"prompts": store.mem_search_prompts(arguments["query"])}
            if name == "mem_history" and allow_memory_history:
                return store.mem_history(arguments["id"], arguments.get("before_version_id"))
            return _error("Unknown memory tool.")
        except (ObservationNotEditable, PromptSearchIndexUnavailable) as exc:
            return _error(str(exc))
        except SessionProjectMismatch:
            return _error("The session is not available for the active project.")
        except SessionClosedError:
            return _error("The session is closed.")
        except ValueError:
            if name == "mem_save":
                return _error("Title and content must be non-empty strings.")
            if name == "mem_update":
                return _error("Provide a positive observation ID and a non-empty title or content.")
            if name == "mem_search":
                return _error("Query must be a non-empty string.")
            if name == "mem_session_summary":
                return _error("Content must be a non-empty string.")
            if name == "mem_search_prompts":
                return _error("Query must be a non-empty string without NUL.")
            if name == "mem_history":
                return _error("Provide a positive observation ID and, optionally, a positive version cursor.")
            return _error("Invalid tool input.")
        except Exception:
            # Do not let the SDK forward internal exception messages to the client.
            return _error("The memory operation failed.")

    if allow_prompt_search or allow_memory_history:
        sdk_tool_handler = server.request_handlers[types.CallToolRequest]

        async def validate_private_reads(request: types.CallToolRequest) -> types.ServerResult:
            # The SDK's validation errors can echo input values.
            if allow_prompt_search and request.params.name == "mem_search_prompts":
                arguments = request.params.arguments or {}
                if set(arguments) != {"query"} or not isinstance(arguments["query"], str):
                    return types.ServerResult(_error("Prompt search requires only a string query."))
            if allow_memory_history and request.params.name == "mem_history":
                arguments = request.params.arguments or {}
                cursor = arguments.get("before_version_id")
                if (set(arguments) - {"id", "before_version_id"} or type(arguments.get("id")) is not int or
                        (cursor is not None and type(cursor) is not int)):
                    return types.ServerResult(_error("Memory history requires an integer ID and an optional integer cursor."))
            return await sdk_tool_handler(request)

        server.request_handlers[types.CallToolRequest] = validate_private_reads

    return server


def _safe_stdio_log(record: logging.LogRecord) -> bool:
    # The pinned SDK can report raw input before dispatching to a tool handler.
    return not record.getMessage().startswith((
        "Failed to validate request:",
        "Message that failed validation:",
        "Failed to validate notification:",
        "Unhandled exception in receive loop:",
        "Received message:",
        "Received exception from stream:",
    ))


async def _run_stdio(server: Server, *, redact_payload_logs: bool = False) -> None:
    loggers = (logging.getLogger(), logging.getLogger(Server.__module__)) if redact_payload_logs else ()
    for logger in loggers:
        logger.addFilter(_safe_stdio_log)
    try:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        for logger in loggers:
            logger.removeFilter(_safe_stdio_log)


def _read_http_verifier(path: Path) -> bytes:
    # Validate the opened descriptor rather than trusting a separate path check.
    # Nonblocking open prevents a FIFO from hanging startup before fstat rejects it.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600):
            raise ValueError("Invalid verifier file metadata")
        verifier = stream.read(66)
    if not re.fullmatch(rb"[0-9a-fA-F]{64}\n?", verifier):
        raise ValueError("Invalid verifier format")
    return bytes.fromhex(verifier.decode("ascii"))


def _has_http_credential(scope: Scope, verifier: bytes) -> bool:
    values = [value for name, value in scope["headers"] if name.lower() == b"authorization"]
    match = _BEARER.fullmatch(values[0]) if len(values) == 1 else None
    return match is not None and hmac.compare_digest(hashlib.sha256(match[1]).digest(), verifier)


def _run_http(server: Server, port: int, *, verifier: bytes | None = None) -> None:
    authority = f"{_LOOPBACK}:{port}"
    origin = f"http://{_LOOPBACK if port == 80 else authority}"
    manager = StreamableHTTPSessionManager(
        app=server,
        json_response=True,
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[_LOOPBACK, authority],
            allowed_origins=[origin],
        ),
    )

    @asynccontextmanager
    async def lifespan(_: Starlette):
        async with manager.run():
            yield

    class McpEndpoint:
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if verifier is not None and not _has_http_credential(scope, verifier):
                response = PlainTextResponse(
                    "Unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"}
                )
                await response(scope, receive, send)
                return
            await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Route("/mcp", McpEndpoint())], lifespan=lifespan)
    previous_level = logging.root.manager.disable
    if verifier is not None:
        # SDK and server diagnostics can render IDs or raw input, even on errors.
        logging.disable(logging.CRITICAL)
    try:
        uvicorn.run(
            app, host=_LOOPBACK, port=port, workers=1, lifespan="on",
            access_log=False, proxy_headers=False, ws="none",
        )
    finally:
        if verifier is not None:
            logging.disable(previous_level)


def main() -> None:
    parser = _StartupParser(description="Run MenSo Memory over local MCP.")
    parser.add_argument("--project-dir", required=True, type=Path, help="Client project directory")
    parser.add_argument("--database", required=True, type=Path, help="SQLite database file")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport (default: stdio)",
    )
    parser.add_argument("--port", type=int, help="Port for streamable-http only (default: 8000)")
    parser.add_argument(
        _HTTP_AUTH_FLAG, action="append", type=Path, metavar="FILE",
        help="Require a Bearer token in streamable-http using a private SHA-256 verifier file",
    )
    parser.add_argument(
        _HTTP_CHAT_FLAG, action="store_true",
        help="Separate writes by OpenCode chat in authenticated streamable-http",
    )
    parser.add_argument(
        _PROMPT_SEARCH_FLAG, action="store_true",
        help="Let the stdio agent read previews of saved user messages (off by default)",
    )
    parser.add_argument(
        _MEMORY_HISTORY_FLAG, action="store_true",
        help="Let a stdio client read prior memory versions by ID (off by default; does not restore them)",
    )
    parser.add_argument(
        _OPENCODE_BIND_FLAG, action="store_true",
        help="Bind writes to OpenCode session metadata (trusted local stdio only; the ID is not authentication)",
    )
    args = parser.parse_args()
    if args.allow_prompt_search and args.transport != "stdio":
        parser.error("--allow-prompt-search requires --transport stdio.")
    if args.allow_memory_history and args.transport != "stdio":
        parser.error("--allow-memory-history requires --transport stdio.")
    if args.bind_opencode_session and args.transport != "stdio":
        parser.error("--bind-opencode-session requires --transport stdio.")
    if args.port is not None:
        if args.transport != "streamable-http":
            parser.error("--port requires --transport streamable-http.")
        if not 1 <= args.port <= 65535:
            parser.error("--port must be between 1 and 65535.")
    if args.http_bind_opencode_chat:
        if args.transport != "streamable-http":
            parser.error(f"{_HTTP_CHAT_FLAG} requires --transport streamable-http.")
        if args.http_auth_verifier is None:
            parser.error(f"{_HTTP_CHAT_FLAG} requires {_HTTP_AUTH_FLAG}.")
    verifier = None
    if args.http_auth_verifier is not None:
        if args.transport != "streamable-http":
            parser.error(f"{_HTTP_AUTH_FLAG} requires --transport streamable-http.")
        if len(args.http_auth_verifier) != 1:
            parser.error(f"{_HTTP_AUTH_FLAG} may be specified only once.")
        try:
            verifier = _read_http_verifier(args.http_auth_verifier[0])
        except (OSError, ValueError):
            parser.error("Invalid HTTP authentication verifier file.")
    try:
        context = SessionContext.open_local(
            args.project_dir, allow_prompt_search=args.allow_prompt_search,
            allow_memory_history=args.allow_memory_history,
        )
        store = MemoryStore(args.database, context)
    except (ProjectResolutionError, OSError, RuntimeError):
        parser.error("Could not resolve the project or database location.")
    server = _build_server(
        store, allow_prompt_search=args.allow_prompt_search, bind_opencode_session=args.bind_opencode_session,
        allow_memory_history=args.allow_memory_history,
        http_chat_project=context.project if args.http_bind_opencode_chat else None,
    )
    if args.transport == "stdio":
        asyncio.run(_run_stdio(server, redact_payload_logs=args.allow_prompt_search or args.allow_memory_history))
    else:
        _run_http(server, 8000 if args.port is None else args.port, verifier=verifier)


if __name__ == "__main__":
    main()

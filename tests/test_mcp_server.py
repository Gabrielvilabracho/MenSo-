import asyncio
import json
import select
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from menso import MemoryStore, SessionContext


_SERVER = Path(__file__).resolve().parents[1] / "mcp_server.py"
_BRIDGE = _SERVER.parent / "plugin/opencode/bridge.py"
_BIND = "--bind-opencode-session"
_SESSION_META = "ai.opencode/sessionID"
_CHAT_A = "ses_123456abcdef00000000000001"
_CHAT_B = "ses_123456abcdef00000000000002"
_FOREIGN_CHAT = "ses_123456abcdef00000000000003"


class McpServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-mcp-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.project_dir = self.root / "client-project-folder"
        config_dir = self.project_dir / ".menso"
        config_dir.mkdir(parents=True)
        (config_dir / "config.json").write_text('{"project": "client-project"}', encoding="utf-8")
        self.db_path = self.root / "memory.sqlite3"

    @asynccontextmanager
    async def client(self, *extra_args):
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-B", str(_SERVER),
                "--project-dir", str(self.project_dir),
                "--database", str(self.db_path),
                *extra_args,
            ],
            cwd=self.root,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=10)) as client:
                await client.initialize()
                yield client

    async def test_stdio_lists_exact_tools_and_runs_memory_flow_in_one_session(self):
        foreign = MemoryStore(self.db_path, SessionContext("other-project", "other-session"))
        foreign.mem_save("Relámpago", "Foreign memory")
        async with self.client() as client:
            tools = (await client.list_tools()).tools
            self.assertEqual(len(tools), 4)
            self.assertEqual(
                {tool.name: set(tool.inputSchema["properties"]) for tool in tools},
                {
                    "mem_save": {"title", "content"},
                    "mem_search": {"query"},
                    "mem_context": set(),
                    "mem_session_summary": {"content"},
                },
            )

            first = await client.call_tool("mem_save", {"title": "Relámpago", "content": "Saved note"})
            second = await client.call_tool("mem_save", {"title": "Second", "content": "Same session"})
            matches = await client.call_tool("mem_search", {"query": "lamp"})
            context = await client.call_tool("mem_context", {})

        for result in (first, second, matches, context):
            self.assertFalse(result.isError, result.content)
        first_id = first.structuredContent["id"]
        second_id = second.structuredContent["id"]
        self.assertIsInstance(first_id, int)
        self.assertNotEqual(first_id, second_id)
        observations = context.structuredContent["observations"]
        self.assertEqual({row["id"] for row in observations}, {first_id, second_id})
        sessions = context.structuredContent["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual({row["session_id"] for row in observations}, {sessions[0]["id"]})
        self.assertEqual(matches.structuredContent, {"observations": [{
            "id": first_id,
            "title": "Relámpago",
            "content": "Saved note",
            "created_at": next(row["created_at"] for row in observations if row["id"] == first_id),
        }]})
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT project FROM sessions WHERE id = ?", (sessions[0]["id"],)).fetchone(),
                ("client-project",),
            )

    async def test_input_errors_do_not_write_or_stop_the_stdio_server(self):
        async with self.client() as client:
            blank = await client.call_tool("mem_save", {"title": "", "content": "Rejected"})
            override = await client.call_tool("mem_context", {"project": "other-project"})
            for result in (blank, override):
                self.assertTrue(result.isError)
                self.assertNotIn("Traceback", str(result.content))
                self.assertNotIn(str(self.root), str(result.content))
            self.assertIn("title", str(blank.content).lower())
            self.assertFalse(self.db_path.exists())

            result = await client.call_tool("mem_context", {})
            self.assertFalse(result.isError, result.content)
            self.assertEqual(result.structuredContent, {"sessions": [], "observations": []})

    async def test_stdio_saves_summary_and_continues_using_same_session(self):
        async with self.client() as client:
            for arguments in ({"content": " "}, {"content": "Rejected", "session_id": "override"}):
                rejected = await client.call_tool("mem_session_summary", arguments)
                self.assertTrue(rejected.isError, rejected.content)
                self.assertFalse(self.db_path.exists())
            summary = await client.call_tool("mem_session_summary", {"content": "Telescope reviewed"})
            note = await client.call_tool("mem_save", {"title": "Next", "content": "Keep going"})
            context = await client.call_tool("mem_context", {})

        for result in (summary, note, context):
            self.assertFalse(result.isError, result.content)
        sessions = context.structuredContent["sessions"]
        rows = context.structuredContent["observations"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["summary"], "Telescope reviewed")
        self.assertEqual({row["id"] for row in rows}, {summary.structuredContent["id"], note.structuredContent["id"]})
        self.assertEqual({row["session_id"] for row in rows}, {sessions[0]["id"]})

    async def test_opencode_binding_keeps_two_conversations_separate(self):
        project = str(self.project_dir.resolve())
        config = self.root.resolve() / ".config/menso/opencode-capture.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({
            project: {"database": str(self.db_path.resolve()), "project": "client-project"},
        }), encoding="utf-8")
        config.chmod(0o600)
        pairs = ((_CHAT_A, "alpha"), (_CHAT_B, "beta"))

        async with self.client(_BIND) as client:
            for session, label in pairs:
                result = subprocess.run(
                    [sys.executable, "-I", "-B", str(_BRIDGE), "record"],
                    input=json.dumps({
                        "directory": project, "sessionID": session,
                        "inboxID": "msg_123456abcdef00000000000001", "text": f"Prompt {label}",
                    }),
                    env={"HOME": str(self.root.resolve())}, cwd=self.root,
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
            for tool in (await client.list_tools()).tools:
                self.assertNotIn(_SESSION_META, tool.inputSchema["properties"])
            for tool, field in (("mem_save", "Memory"), ("mem_session_summary", "Summary")):
                results = await asyncio.gather(*(
                    client.call_tool(
                        tool, {"content": f"{field} {label}", **({"title": label} if tool == "mem_save" else {})},
                        meta={_SESSION_META: session, "project": "foreign", "database": str(self.root / "wrong.sqlite3"),
                              "capture_user_prompts": True, "allow_prompt_search": True},
                    ) for session, label in pairs
                ))
                for result in results:
                    self.assertFalse(result.isError, result.content)
            self.assertFalse((self.root / "wrong.sqlite3").exists())
            self.assertNotIn("mem_search_prompts", {t.name for t in (await client.list_tools()).tools})
            context = await client.call_tool("mem_context", {})
            search = await client.call_tool("mem_search", {"query": "Memory"}, meta={_SESSION_META: "ignored"})

        self.assertEqual({r["id"]: r["summary"] for r in context.structuredContent["sessions"]},
                         {_CHAT_A: "Summary alpha", _CHAT_B: "Summary beta"})
        self.assertEqual({r["content"] for r in search.structuredContent["observations"]},
                         {"Memory alpha", "Memory beta"})
        with closing(sqlite3.connect(self.db_path)) as db:
            for session, label in pairs:
                self.assertEqual(db.execute(
                    """SELECT s.project, p.content, s.summary FROM sessions s
                       JOIN user_prompts p ON p.session_id = s.id WHERE s.id = ?""", (session,),
                ).fetchall(), [("client-project", f"Prompt {label}", f"Summary {label}")])
                self.assertEqual(db.execute(
                    "SELECT content FROM observations WHERE session_id = ? ORDER BY id", (session,),
                ).fetchall(), [(f"Memory {label}",), (f"Summary {label}",)])

    async def test_opencode_binding_rejects_missing_invalid_and_foreign_session_metadata(self):
        writes = (
            ("mem_save", {"title": "Synthetic", "content": "Note"}),
            ("mem_session_summary", {"content": "Summary"}),
        )
        async with self.client(_BIND) as client:
            for tool, arguments in writes:
                for meta in (None, {"sessionID": _CHAT_A}, *(
                    {_SESSION_META: value} for value in ("synthetic-secret-marker", _CHAT_A + "\n", 42, [], None)
                )):
                    result = await client.call_tool(tool, arguments, meta=meta)
                    self.assertTrue(result.isError)
                    self.assertIn("requires a valid OpenCode session ID", result.content[0].text)
                    self.assertNotIn("synthetic-secret-marker", str(result.content))
                    self.assertFalse(self.db_path.exists())
                fake_arg = await client.call_tool(tool, {**arguments, _SESSION_META: _CHAT_A})
                self.assertTrue(fake_arg.isError)
                self.assertFalse(self.db_path.exists())

            MemoryStore(self.db_path, SessionContext("other-project", _FOREIGN_CHAT)).mem_save("Fixture", "Foreign")
            before = self.db_path.read_bytes()
            for tool, arguments in writes:
                result = await client.call_tool(tool, arguments, meta={_SESSION_META: _FOREIGN_CHAT})
                self.assertTrue(result.isError)
                self.assertEqual(result.content[0].text, "The session is not available for the active project.")
                self.assertEqual(self.db_path.read_bytes(), before)

            for tool, arguments in writes:
                result = await client.call_tool(tool, arguments, meta={_SESSION_META: _CHAT_A})
                self.assertFalse(result.isError, result.content)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT id, summary FROM sessions WHERE project = 'client-project'").fetchall(),
                             [(_CHAT_A, "Summary")])
            self.assertEqual(db.execute("SELECT count(*) FROM user_prompts").fetchone(), (0,))

    async def test_stdio_without_binding_ignores_opencode_metadata(self):
        async with self.client() as client:
            closed = await client.call_tool("mem_session_end", {}, meta={_SESSION_META: _CHAT_A})
            self.assertTrue(closed.isError)
            self.assertFalse(self.db_path.exists())
            first = await client.call_tool("mem_save", {"title": "Legacy", "content": "Synthetic note"},
                                           meta={_SESSION_META: _CHAT_A})
            second = await client.call_tool("mem_session_summary", {"content": "Synthetic summary"},
                                            meta={_SESSION_META: _CHAT_B})
            self.assertFalse(first.isError, first.content)
            self.assertFalse(second.isError, second.content)
        with closing(sqlite3.connect(self.db_path)) as db:
            sessions = db.execute("SELECT id, summary FROM sessions").fetchall()
            self.assertEqual(len(sessions), 1)
            self.assertNotIn(sessions[0][0], (_CHAT_A, _CHAT_B))
            self.assertEqual(sessions[0][1], "Synthetic summary")
            self.assertEqual(db.execute("SELECT DISTINCT session_id FROM observations").fetchall(),
                             [(sessions[0][0],)])

    async def test_bound_close_is_explicit_and_uses_only_native_metadata(self):
        async with self.client(_BIND) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertEqual(tools["mem_session_end"].inputSchema,
                             {"type": "object", "properties": {}, "required": [], "additionalProperties": False})
            for arguments, meta, diagnostic in (
                ({}, None, "requires a valid OpenCode session ID"),
                ({}, {_SESSION_META: _CHAT_A + "\n"}, "requires a valid OpenCode session ID"),
                ({"session_id": _CHAT_B}, {_SESSION_META: _CHAT_A}, None),
                ({}, {_SESSION_META: _CHAT_A}, "not available for the active project"),
            ):
                denied = await client.call_tool("mem_session_end", arguments, meta=meta)
                self.assertTrue(denied.isError)
                if diagnostic:
                    self.assertIn(diagnostic, denied.content[0].text)
                self.assertFalse(self.db_path.exists())
            for session, label in ((_CHAT_A, "Alpha"), (_CHAT_B, "Bravo")):
                written = await client.call_tool("mem_session_summary", {"content": label},
                                                 meta={_SESSION_META: session})
                self.assertFalse(written.isError, written.content)
            MemoryStore(self.db_path, SessionContext("other-project", _FOREIGN_CHAT)).mem_save("Fixture", "Foreign")
            before = self.db_path.read_bytes()
            foreign = await client.call_tool("mem_session_end", {}, meta={_SESSION_META: _FOREIGN_CHAT})
            self.assertTrue(foreign.isError)
            self.assertIn("not available for the active project", foreign.content[0].text)
            self.assertEqual(self.db_path.read_bytes(), before)
            first = await client.call_tool("mem_session_end", {}, meta={_SESSION_META: _CHAT_A})
            repeat = await client.call_tool("mem_session_end", {}, meta={_SESSION_META: _CHAT_A})
            for closed in (first, repeat):
                self.assertFalse(closed.isError, closed.content)
                self.assertEqual(closed.structuredContent["session_id"], _CHAT_A)
                self.assertTrue(closed.structuredContent["ended_at"])
            self.assertEqual(first.structuredContent, repeat.structuredContent)
            rejected = await client.call_tool("mem_save", {"title": "Rejected", "content": "Synthetic"},
                                              meta={_SESSION_META: _CHAT_A})
            self.assertTrue(rejected.isError)
            self.assertIn("closed", rejected.content[0].text)
            saved = await client.call_tool("mem_save", {"title": "Open", "content": "Synthetic"},
                                           meta={_SESSION_META: _CHAT_B})
            self.assertFalse(saved.isError, saved.content)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute(
                "SELECT id, summary, ended_at FROM sessions WHERE project = 'client-project' ORDER BY id"
            ).fetchall(), [(_CHAT_A, "Alpha", first.structuredContent["ended_at"]), (_CHAT_B, "Bravo", None)])

    async def test_update_is_bound_stdio_only_and_uses_request_session(self):
        memory = MemoryStore(self.db_path, SessionContext("client-project", _CHAT_A)).mem_save(
            "Fixture", "Before revision"
        )
        async with self.client() as client:
            self.assertNotIn("mem_update", {tool.name for tool in (await client.list_tools()).tools})
            refused = await client.call_tool("mem_update", {"id": memory, "title": "Blocked"},
                                             meta={_SESSION_META: _CHAT_B})
            self.assertTrue(refused.isError)
        async with self.client(_BIND) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertEqual(set(tools["mem_update"].inputSchema["properties"]), {"id", "title", "content"})
            before = self.db_path.read_bytes()
            for arguments, meta in (
                ({"id": memory, "title": "Blocked"}, None),
                ({"id": memory, "title": "Blocked"}, {_SESSION_META: "bad"}),
                ({"id": memory, "title": "Blocked", "session_id": _CHAT_A}, {_SESSION_META: _CHAT_B}),
                ({"id": memory}, {_SESSION_META: _CHAT_B}),
                ({"id": memory, "content": " "}, {_SESSION_META: _CHAT_B}),
            ):
                refused = await client.call_tool("mem_update", arguments, meta=meta)
                self.assertTrue(refused.isError)
                self.assertEqual(self.db_path.read_bytes(), before)
            edited = await client.call_tool("mem_update", {"id": memory, "content": "After revision"},
                                            meta={_SESSION_META: _CHAT_B, "project": "forged"})
            self.assertFalse(edited.isError, edited.content)
            self.assertEqual(edited.structuredContent, {"id": memory, "updated": True})
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT session_id, content FROM observations").fetchall(),
                             [(_CHAT_A, "After revision")])
            self.assertEqual(db.execute(
                "SELECT observation_id, editor_session_id FROM observation_versions"
            ).fetchall(), [(memory, _CHAT_B)])

    async def test_memory_history_is_independently_opted_in_over_stdio(self):
        memory_store = MemoryStore(self.db_path, SessionContext("client-project", _CHAT_A))
        memory = memory_store.mem_save("Old title", "Exact prior text\n")
        memory_store.mem_update(memory, title="New title", content="Replacement")
        before = self.db_path.read_bytes()
        for flags, enabled in (((), False), (("--allow-prompt-search", _BIND), False),
                               (("--allow-memory-history",), True)):
            async with self.client(*flags) as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                self.assertEqual("mem_history" in tools, enabled)
                if enabled:
                    self.assertEqual(set(tools["mem_history"].inputSchema["properties"]), {"id", "before_version_id"})
                    self.assertNotIn("mem_search_prompts", tools)
                    invalid = await client.call_tool("mem_history", {"id": "Exact prior text\n"})
                    self.assertTrue(invalid.isError)
                    self.assertNotIn("Exact prior text", str(invalid.content))
                    override = await client.call_tool("mem_history", {"id": memory, "project": "forged"})
                    self.assertTrue(override.isError)
                result = await client.call_tool("mem_history", {"id": memory}, meta={"project": "forged"})
                if enabled:
                    self.assertFalse(result.isError, result.content)
                    version, = result.structuredContent["versions"]
                    self.assertEqual((version["title"], version["content"]), ("Old title", "Exact prior text\n"))
                    self.assertNotIn("next_before_version_id", result.structuredContent)
                else:
                    self.assertTrue(result.isError)
            self.assertEqual(self.db_path.read_bytes(), before)

    def test_memory_history_flag_requires_stdio_and_exact_spelling(self):
        for args, message in (
            (["--transport", "streamable-http", "--allow-memory-history"],
             b"--allow-memory-history requires --transport stdio."),
            (["--allow-memory-histor"], b"unrecognized arguments: --allow-memory-histor"),
        ):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-B", str(_SERVER), "--project-dir", str(self.project_dir),
                     "--database", str(self.db_path), *args],
                    input=b"", capture_output=True, timeout=5,
                )
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(message, result.stderr)
                self.assertFalse(self.db_path.exists())

    def test_binding_requires_exact_flag_and_stdio(self):
        for args, message in (
            (["--transport", "streamable-http", _BIND], b"--bind-opencode-session requires --transport stdio"),
            (["--bind-opencode-sessio"], b"unrecognized arguments: --bind-opencode-sessio"),
        ):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-B", str(_SERVER), "--project-dir", str(self.project_dir),
                     "--database", str(self.db_path), *args],
                    input=b"", capture_output=True, timeout=5,
                )
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(message, result.stderr)
                self.assertFalse(self.db_path.exists())

    def test_existing_stdio_port_error_keeps_exact_stderr(self):
        result = subprocess.run(
            [sys.executable, "-B", str(_SERVER), "--project-dir", str(self.project_dir),
             "--database", str(self.db_path), "--port", "9999"],
            input=b"", capture_output=True, timeout=5, env={"COLUMNS": "80"},
        )
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertEqual(
            result.stderr,
            b"usage: mcp_server.py [-h] --project-dir PROJECT_DIR --database DATABASE\n"
            b"                     [--transport {stdio,streamable-http}] [--port PORT]\n"
            b"                     [--allow-prompt-search]\n"
            b"mcp_server.py: error: --port requires --transport streamable-http.\n",
        )
        self.assertFalse(self.db_path.exists())

    def test_explicit_http_port_is_rejected_in_stdio(self):
        for transport in ([], ["--transport", "stdio"]):
            with self.subTest(transport=transport):
                result = subprocess.run(
                    [
                        sys.executable, "-B", str(_SERVER), *transport,
                        "--port", "59117",
                        "--project-dir", str(self.project_dir),
                        "--database", str(self.db_path),
                    ],
                    input=b"", capture_output=True, timeout=5,
                )
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"--port requires --transport streamable-http", result.stderr)
                self.assertFalse(self.db_path.exists())

    def test_http_auth_flag_is_rejected_in_stdio(self):
        result = subprocess.run(
            [sys.executable, "-B", str(_SERVER), "--project-dir", str(self.project_dir),
             "--database", str(self.db_path), "--http-auth-verifier", str(self.root / "verifier")],
            input=b"", capture_output=True, timeout=5,
        )
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertIn(b"--http-auth-verifier requires --transport streamable-http.", result.stderr)
        self.assertFalse(self.db_path.exists())

    async def test_stdio_prompt_search_requires_explicit_flag(self):
        config = self.project_dir / ".menso" / "config.json"
        config.write_text('{"project":"client-project","allow_prompt_search":true}', encoding="utf-8")
        writer = MemoryStore(
            self.db_path, SessionContext("client-project", "captured", capture_user_prompts=True)
        )
        prompt = writer.record_user_prompt("message-1", "Synthetic relámpago")
        before = self.db_path.read_bytes()

        async with self.client() as client:
            self.assertCountEqual(
                [tool.name for tool in (await client.list_tools()).tools],
                ["mem_save", "mem_search", "mem_context", "mem_session_summary"],
            )
            denied = await client.call_tool(
                "mem_search_prompts", {"query": "lamp", "allow_prompt_search": True}
            )
            self.assertTrue(denied.isError)

        async with self.client("--allow-prompt-search") as client:
            tools = {tool.name: tool.inputSchema for tool in (await client.list_tools()).tools}
            self.assertCountEqual(
                tools, ["mem_save", "mem_search", "mem_context", "mem_session_summary", "mem_search_prompts"]
            )
            self.assertEqual(tools["mem_search_prompts"]["required"], ["query"])
            self.assertFalse(tools["mem_search_prompts"]["additionalProperties"])
            invalid = await client.call_tool("mem_search_prompts", {"query": ["Synthetic relámpago"]})
            self.assertTrue(invalid.isError)
            self.assertNotIn("Synthetic relámpago", str(invalid.content))
            override = await client.call_tool("mem_search_prompts", {"query": "lamp", "project": "other"})
            self.assertTrue(override.isError)
            result = await client.call_tool("mem_search_prompts", {"query": "lamp"})
            self.assertFalse(result.isError, result.content)
            self.assertEqual(
                [row["id"] for row in result.structuredContent["prompts"]], [prompt]
            )
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_prompt_search_flag_is_rejected_for_http_or_when_abbreviated(self):
        for args, message in (
            (["--transport", "streamable-http", "--allow-prompt-search"],
             b"--allow-prompt-search requires --transport stdio"),
            (["--allow-prompt-searc"], b"unrecognized arguments: --allow-prompt-searc"),
        ):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-B", str(_SERVER), "--project-dir", str(self.project_dir),
                     "--database", str(self.db_path), *args],
                    input=b"", capture_output=True, timeout=5,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertIn(message, result.stderr)
                self.assertFalse(self.db_path.exists())

    def test_existing_project_dir_abbreviation_remains_supported(self):
        result = subprocess.run(
            [sys.executable, "-B", str(_SERVER), "--project-d", str(self.project_dir),
             "--database", str(self.db_path)],
            input=b"", capture_output=True, timeout=10,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
        self.assertFalse(self.db_path.exists())

    def test_malformed_prompt_search_request_does_not_log_values(self):
        marker = "synthetic-validation-marker"
        writer = MemoryStore(
            self.db_path, SessionContext("client-project", "saved", capture_user_prompts=True)
        )
        writer.record_user_prompt("fixture", marker)
        before = self.db_path.read_bytes()
        cmd = [
            sys.executable, "-B", str(_SERVER), "--project-dir", str(self.project_dir),
            "--database", str(self.db_path), "--allow-prompt-search",
        ]
        stderr_path = self.root / "server.stderr"
        with stderr_path.open("wb") as stderr, subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, bufsize=0,
        ) as server:
            def send(method, params, request_id=None):
                message = {"jsonrpc": "2.0", "method": method, "params": params}
                if request_id is not None:
                    message["id"] = request_id
                server.stdin.write(json.dumps(message).encode() + b"\n")

            def read_reply():
                self.assertTrue(select.select([server.stdout], [], [], 10)[0])
                return json.loads(server.stdout.readline())

            try:
                send("initialize", {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "regression-test", "version": "1"},
                }, 1)
                self.assertEqual(read_reply()["id"], 1)
                send("notifications/initialized", {})
                send("tools/call", {"name": "mem_search_prompts", "arguments": [marker]}, 2)
                reply = read_reply()
                self.assertEqual(reply["error"]["code"], -32602)
                self.assertEqual(reply["error"]["message"], "Invalid request parameters")
                self.assertNotIn(marker, json.dumps(reply))
                server.stdin.close()
                self.assertEqual(server.wait(timeout=10), 0)
            finally:
                if server.poll() is None:
                    server.kill()
        self.assertNotIn(marker.encode(), stderr_path.read_bytes())
        self.assertEqual(self.db_path.read_bytes(), before)

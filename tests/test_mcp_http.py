import asyncio
import hashlib
import io
import os
import socket
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, redirect_stderr
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import mcp_server
from menso import MemoryStore, SessionContext


_SERVER = Path(__file__).resolve().parents[1] / "mcp_server.py"
_AUTH_FLAG = "--http-auth-verifier"
_CHAT_FLAG = "--http-bind-opencode-chat"
_CHAT_META = "ai.opencode/sessionID"
_CHAT_A = "ses_123456abcdef00000000000001"
_CHAT_B = "ses_123456abcdef00000000000002"
_TOKEN = "fixture_" + "a1" * 24
_REPLACEMENT = "replacement_" + "b2" * 24
_BODY_MARKER = "synthetic-request-body-marker"


class _HttpFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-mcp-http-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.project = self.root / "project"
        config = self.project / ".menso"
        config.mkdir(parents=True)
        (config / "config.json").write_text('{"project": "client-project"}', encoding="utf-8")
        self.db_path = self.root / "memory.sqlite3"

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.log_path = self.root / "server.log"

    def command(self, *args):
        return [
            sys.executable, "-B", str(_SERVER),
            "--transport", "streamable-http", "--port", str(self.port),
            "--project-dir", str(self.project), "--database", str(self.db_path), *args,
        ]

    async def start_server(self, *args):
        with self.log_path.open("wb") as log:
            self.process = await asyncio.create_subprocess_exec(
                *self.command(*args), cwd=self.root, stdout=log, stderr=log,
            )
        self.addAsyncCleanup(self.stop_server)
        try:
            async with asyncio.timeout(10):
                while True:
                    if self.process.returncode is not None:
                        self.fail(f"HTTP server exited during startup:\n{self.log_path.read_text()}")
                    try:
                        _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                    except ConnectionRefusedError:
                        await asyncio.sleep(0.05)
                    else:
                        writer.close()
                        await writer.wait_closed()
                        break
        except TimeoutError:
            self.fail(f"HTTP server did not start:\n{self.log_path.read_text()}")

    async def stop_server(self):
        if self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=5)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()

    @asynccontextmanager
    async def client(self, headers=None):
        async with httpx.AsyncClient(trust_env=False, timeout=10, headers=headers) as http:
            async with streamable_http_client(self.url, http_client=http) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=10)) as client:
                    await client.initialize()
                    yield client


class McpHttpTests(_HttpFixture):
    async def asyncSetUp(self):
        await self.start_server()

    async def test_http_memory_flow_reuses_session_across_mcp_connections(self):
        other = MemoryStore(self.db_path, SessionContext("other-project", "other-session"))
        other.mem_save("Relámpago", "Other project")

        async with self.client() as client:
            tools = (await client.list_tools()).tools
            self.assertCountEqual(
                [tool.name for tool in tools],
                ["mem_save", "mem_search", "mem_context", "mem_session_summary"],
            )
            closed = await client.call_tool("mem_session_end", {})
            self.assertTrue(closed.isError)
            edited = await client.call_tool("mem_update", {"id": 1, "content": "Blocked"})
            self.assertTrue(edited.isError)
            history = await client.call_tool("mem_history", {"id": 1})
            self.assertTrue(history.isError)
            rejected = await client.call_tool(
                "mem_save", {"title": "Rejected", "content": "Note", "project": "other-project"}
            )
            self.assertTrue(rejected.isError)
            saved = await client.call_tool("mem_save", {"title": "Relámpago", "content": "Saved note"})
            self.assertFalse(saved.isError, saved.content)
            first_id = saved.structuredContent["id"]
            matches = await client.call_tool("mem_search", {"query": "lamp"})
            self.assertFalse(matches.isError, matches.content)
            self.assertEqual([row["id"] for row in matches.structuredContent["observations"]], [first_id])

        async with self.client() as client:
            saved = await client.call_tool("mem_save", {"title": "Second", "content": "Same session"},
                                           meta={_CHAT_META: _CHAT_A})
            self.assertFalse(saved.isError, saved.content)
            second_id = saved.structuredContent["id"]
            result = await client.call_tool("mem_context", {})
            self.assertFalse(result.isError, result.content)

        sessions = result.structuredContent["sessions"]
        observations = result.structuredContent["observations"]
        self.assertEqual(len(sessions), 1)
        self.assertCountEqual([row["id"] for row in observations], [first_id, second_id])
        self.assertEqual({row["session_id"] for row in observations}, {sessions[0]["id"]})
        print(f"Tested Streamable HTTP endpoint: {self.url}")

    async def test_http_summary_can_be_retrieved_from_a_new_connection(self):
        async with self.client() as client:
            rejected = await client.call_tool(
                "mem_session_summary", {"content": "Rejected", "project": "other-project"}
            )
            self.assertTrue(rejected.isError, rejected.content)
            self.assertFalse(self.db_path.exists())
            summary = await client.call_tool("mem_session_summary", {"content": "Microscope ready"})
            self.assertFalse(summary.isError, summary.content)

        async with self.client() as client:
            matches = await client.call_tool("mem_search", {"query": "microscope"})
            context = await client.call_tool("mem_context", {})
        for result in (matches, context):
            self.assertFalse(result.isError, result.content)
        self.assertEqual(
            [row["id"] for row in matches.structuredContent["observations"]],
            [summary.structuredContent["id"]],
        )
        self.assertEqual(
            [row["summary"] for row in context.structuredContent["sessions"]],
            ["Microscope ready"],
        )


class McpHttpAuthTests(_HttpFixture):
    def write_verifier(self, token):
        path = self.root / "verifier"
        replacement = self.root / "new-verifier"
        fd = os.open(replacement, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(hashlib.sha256(token.encode()).hexdigest() + "\n")
        replacement.replace(path)
        return path

    async def test_invalid_verifier_fails_before_binding(self):
        path = self.write_verifier(_TOKEN)
        symlink = self.root / "symlink"
        symlink.symlink_to(path)
        fifo = self.root / "fifo"
        os.mkfifo(fifo, 0o600)
        loose = self.root / "loose"
        loose.write_bytes(path.read_bytes())
        loose.chmod(0o644)
        malformed = self.root / "malformed"
        malformed.write_text(_TOKEN, encoding="ascii")
        malformed.chmod(0o600)
        for invalid in (self.root / "missing", self.root, symlink, fifo, loose, malformed):
            with self.subTest(file=invalid.name):
                with patch.object(sys, "argv", self.command(_AUTH_FLAG, str(invalid))[2:]), \
                        patch.object(mcp_server.uvicorn, "run") as bind, \
                        redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as failure:
                        mcp_server.main()
                    self.assertEqual(failure.exception.code, 2)
                    self.assertIn("Invalid HTTP authentication verifier file.", stderr.getvalue())
                    bind.assert_not_called()
                self.assertFalse(self.db_path.exists())

        def foreign_owner(fd):
            info = os_fstat(fd)
            return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1)

        os_fstat = os.fstat
        with patch.object(sys, "argv", self.command(_AUTH_FLAG, str(path))[2:]), \
                patch.object(mcp_server.uvicorn, "run") as bind, \
                patch.object(os, "fstat", side_effect=foreign_owner), \
                redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as failure:
                mcp_server.main()
            self.assertEqual(failure.exception.code, 2)
            self.assertIn("Invalid HTTP authentication verifier file.", stderr.getvalue())
            bind.assert_not_called()
        self.assertFalse(self.db_path.exists())

        process = await asyncio.create_subprocess_exec(
            *self.command(_AUTH_FLAG, str(malformed)), cwd=self.root,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.assertEqual((process.returncode, stdout), (2, b""))
        self.assertIn(b"Invalid HTTP authentication verifier file.", stderr)
        self.assertNotIn(_TOKEN.encode(), stderr)

    def test_duplicate_verifier_paths_fail_before_binding(self):
        valid = self.write_verifier(_TOKEN)
        missing = self.root / "missing-verifier"
        store = MemoryStore(self.db_path, SessionContext("client-project", "fixture"))
        store.mem_save("Fixture", "Persisted data must not change")
        before = hashlib.sha256(self.db_path.read_bytes()).digest()

        for paths in ((missing, valid), (valid, missing), (valid, valid)):
            with self.subTest(paths=paths):
                argv = self.command(_AUTH_FLAG, str(paths[0]), _AUTH_FLAG, str(paths[1]))[2:]
                with patch.object(sys, "argv", argv), \
                        patch.object(mcp_server.uvicorn, "run") as bind, \
                        redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as failure:
                        mcp_server.main()
                    self.assertEqual(failure.exception.code, 2)
                    self.assertIn(f"{_AUTH_FLAG} may be specified only once.", stderr.getvalue())
                    bind.assert_not_called()
                self.assertEqual(hashlib.sha256(self.db_path.read_bytes()).digest(), before)

    async def test_rejects_all_transport_methods_without_receive_dispatch_or_sqlite(self):
        path = self.write_verifier(_TOKEN)
        valid = f"Bearer {_TOKEN}".encode()
        with patch.object(sys, "argv", self.command(_AUTH_FLAG, str(path))[2:]), \
                patch.object(mcp_server.uvicorn, "run") as bind, \
                patch.object(mcp_server.StreamableHTTPSessionManager, "handle_request",
                             new_callable=AsyncMock) as dispatch, \
                patch("menso.storage.sqlite3.connect") as connect:
            mcp_server.main()
            app = bind.call_args.args[0]
            expected = None
            for method in ("POST", "GET", "DELETE"):
                for headers in (
                    [], [valid, valid], [b"Basic fixture"], [b"Bearer"],
                    [valid + b", " + valid], [b"Bearer wrong"],
                ):
                    with self.subTest(method=method, credential_count=len(headers)):
                        messages = []
                        receive = AsyncMock(side_effect=AssertionError("request body was read"))

                        async def send(message):
                            messages.append(message)

                        await app(
                            {"type": "http", "path": "/mcp", "method": method,
                             "headers": [(b"authorization", h) for h in headers]},
                            receive, send,
                        )
                        self.assertEqual(messages[0]["status"], 401)
                        self.assertIn((b"www-authenticate", b"Bearer"), messages[0]["headers"])
                        if expected is None:
                            expected = messages
                        self.assertEqual(messages, expected)
                        receive.assert_not_awaited()
            dispatch.assert_not_awaited()
            connect.assert_not_called()
            self.assertFalse(self.db_path.exists())

    async def test_authenticated_loopback_keeps_host_origin_checks_and_logs_no_request_data(self):
        path = self.write_verifier(_TOKEN)
        await self.start_server(_AUTH_FLAG, str(path))
        auth = {"Authorization": f"Bearer {_TOKEN}"}
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            for invalid, status in (
                ({"Host": "invalid.example"}, 421), ({"Origin": "http://invalid.example"}, 403)
            ):
                response = await http.post(self.url, json={}, headers={**auth, **invalid})
                self.assertEqual(response.status_code, status)
                self.assertFalse(self.db_path.exists())

        async with httpx.AsyncClient(trust_env=False, timeout=5, headers=auth) as http:
            async with streamable_http_client(self.url, http_client=http) as (read, write, get_id):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=5)) as client:
                    await client.initialize()
                    transport_id = get_id()
                    self.assertTrue(transport_id)
                    saved = await client.call_tool(
                        "mem_save", {"title": "Synthetic", "content": _BODY_MARKER}
                    )
                    self.assertFalse(saved.isError)
                    self.assertIsInstance(saved.structuredContent["id"], int)
                    malformed = await http.post(
                        self.url, content=f'{{ "{_BODY_MARKER}"',
                        headers={"Content-Type": "application/json",
                                 "Accept": "application/json, text/event-stream",
                                 "Mcp-Session-Id": transport_id},
                    )
                    self.assertEqual(malformed.status_code, 400)
                    self.assertNotIn(_TOKEN, malformed.text)
        await self.stop_server()
        output = self.log_path.read_bytes()
        for marker in (_TOKEN, _BODY_MARKER, transport_id):
            self.assertNotIn(marker.encode(), output)
        self.assertNotIn(b"authorization", output.lower())

    async def test_replacement_is_applied_only_after_restart(self):
        path = self.write_verifier(_TOKEN)
        await self.start_server(_AUTH_FLAG, str(path))
        self.write_verifier(_REPLACEMENT)
        async with self.client({"Authorization": f"Bearer {_TOKEN}"}):
            pass
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            premature = await http.get(self.url, headers={"Authorization": f"Bearer {_REPLACEMENT}"})
            self.assertEqual(premature.status_code, 401)
        await self.stop_server()
        await self.start_server(_AUTH_FLAG, str(path))
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            for method in ("POST", "GET", "DELETE"):
                rejected = await http.request(method, self.url, headers={"Authorization": f"Bearer {_TOKEN}"})
                self.assertEqual(rejected.status_code, 401)
        async with self.client({"Authorization": f"Bearer {_REPLACEMENT}"}) as client:
            result = await client.call_tool("mem_context", {})
            self.assertEqual(result.structuredContent, {"sessions": [], "observations": []})
        self.assertFalse(self.db_path.exists())

    def test_chat_binding_requires_http_and_a_verifier_before_binding(self):
        verifier = self.write_verifier(_TOKEN)
        for args, error in (
            (("--transport", "stdio", _AUTH_FLAG, str(verifier), _CHAT_FLAG),
             f"{_CHAT_FLAG} requires --transport streamable-http."),
            ((_CHAT_FLAG,), f"{_CHAT_FLAG} requires {_AUTH_FLAG}."),
            ((_AUTH_FLAG, str(self.root / "missing"), _CHAT_FLAG),
             "Invalid HTTP authentication verifier file."),
        ):
            argv = self.command(*args)[2:]
            if args[0] == "--transport":
                argv = [str(_SERVER), "--project-dir", str(self.project),
                        "--database", str(self.db_path), *args]
            with self.subTest(args=args), \
                    patch.object(sys, "argv", argv), \
                    patch.object(mcp_server.uvicorn, "run") as bind, \
                    redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as failure:
                    mcp_server.main()
                self.assertEqual(failure.exception.code, 2)
                self.assertIn(error, stderr.getvalue())
                bind.assert_not_called()
                self.assertFalse(self.db_path.exists())

    async def test_chat_binding_on_one_transport_survives_restart_and_keeps_project_reads_shared(self):
        args = (_AUTH_FLAG, str(self.write_verifier(_TOKEN)), _CHAT_FLAG)
        auth = {"Authorization": f"Bearer {_TOKEN}"}
        # A stdio session with the same native chat ID must not be modified.
        stdio = MemoryStore(self.db_path, SessionContext("client-project", _CHAT_A))
        stdio.mem_session_summary("Stdio summary")
        foreign = MemoryStore(self.db_path, SessionContext("foreign-project", "foreign-session"))
        foreign.mem_save("Thread fixture", "Foreign note")
        await self.start_server(*args)
        notes = {}
        summaries = {}
        async with self.client(auth) as client:
            tools = (await client.list_tools()).tools
            self.assertCountEqual([tool.name for tool in tools],
                                  ["mem_save", "mem_search", "mem_context", "mem_session_summary"])
            for tool in ("mem_session_end", "mem_update", "mem_history"):
                self.assertTrue((await client.call_tool(tool, {}, meta={_CHAT_META: _CHAT_A})).isError)
            for chat, label in ((_CHAT_A, "A first"), (_CHAT_B, "B first"), (_CHAT_A, "A second")):
                meta = {_CHAT_META: chat, "project": "foreign-project"}
                note = await client.call_tool(
                    "mem_save", {"title": "Thread fixture", "content": label}, meta=meta,
                )
                summary = await client.call_tool("mem_session_summary", {"content": f"Summary {label}"}, meta=meta)
                for result in (note, summary):
                    self.assertFalse(result.isError, result.content)
                    self.assertEqual(set(result.structuredContent), {"id"})
                notes[label] = note.structuredContent["id"]
                summaries[label] = summary.structuredContent["id"]
            matches = await client.call_tool("mem_search", {"query": "Thread fixture"})
            self.assertEqual({row["id"] for row in matches.structuredContent["observations"]}, set(notes.values()))
            context = (await client.call_tool("mem_context", {})).structuredContent

        by_note = {row["id"]: row["session_id"] for row in context["observations"]}
        a = by_note[notes["A first"]]
        b = by_note[notes["B first"]]
        self.assertEqual(by_note[notes["A second"]], a)
        self.assertNotEqual(a, b)
        self.assertEqual({label: by_note[id_] for label, id_ in summaries.items()},
                         {"A first": a, "B first": b, "A second": a})
        self.assertEqual(len(set(summaries.values())), 3)
        self.assertNotIn(_CHAT_A, a)
        self.assertNotIn(_CHAT_B, b)
        self.assertEqual({row["id"]: row["summary"] for row in context["sessions"]},
                         {_CHAT_A: "Stdio summary", a: "Summary A second", b: "Summary B first"})
        await self.stop_server()
        for chat in (_CHAT_A, _CHAT_B):
            self.assertNotIn(chat.encode(), self.log_path.read_bytes())
        self.assertNotIn(_CHAT_B.encode(), self.db_path.read_bytes())

        await self.start_server(*args)
        async with self.client(auth) as client:
            summary = await client.call_tool("mem_session_summary", {"content": "Summary A restarted"},
                                             meta={_CHAT_META: _CHAT_A})
            self.assertFalse(summary.isError, summary.content)
            context = (await client.call_tool("mem_context", {})).structuredContent
            self.assertEqual({row["id"]: row["summary"] for row in context["sessions"]},
                             {_CHAT_A: "Stdio summary", a: "Summary A restarted", b: "Summary B first"})
            self.assertEqual([row["session_id"] for row in context["observations"]
                              if row["id"] == summary.structuredContent["id"]], [a])

        # The same chat ID in another project using this database has its own identity.
        await self.stop_server()
        (self.project / ".menso" / "config.json").write_text('{"project": "foreign-project"}', encoding="utf-8")
        await self.start_server(*args)
        async with self.client(auth) as client:
            summary = await client.call_tool("mem_session_summary", {"content": "Other project summary"},
                                             meta={_CHAT_META: _CHAT_A})
            self.assertFalse(summary.isError, summary.content)
            context = (await client.call_tool("mem_context", {})).structuredContent
            self.assertEqual(len(context["sessions"]), 2)
            self.assertFalse({a, b, _CHAT_A} & {row["id"] for row in context["sessions"]})

    async def test_chat_binding_rejects_missing_invalid_and_unauthenticated_chat_without_writes(self):
        await self.start_server(_AUTH_FLAG, str(self.write_verifier(_TOKEN)), _CHAT_FLAG)
        auth = {"Authorization": f"Bearer {_TOKEN}"}
        writes = (("mem_save", {"title": "Fixture", "content": "Rejected"}),
                  ("mem_session_summary", {"content": "Rejected"}))
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            for name, arguments in writes:
                response = await http.post(
                    self.url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": name, "arguments": arguments,
                                               "_meta": {_CHAT_META: _CHAT_A}}},
                )
                self.assertEqual(response.status_code, 401)
        self.assertFalse(self.db_path.exists())
        async with self.client(auth) as client:
            for name, arguments in writes:
                for meta in (None, {"sessionID": _CHAT_A}, {_CHAT_META: _CHAT_A + "\n"}, {_CHAT_META: 42}):
                    result = await client.call_tool(name, arguments, meta=meta)
                    self.assertTrue(result.isError)
                    self.assertNotIn(_CHAT_A, str(result.content))
                    self.assertFalse(self.db_path.exists())
                fallback = await client.call_tool(name, {**arguments, _CHAT_META: _CHAT_A})
                self.assertTrue(fallback.isError)
                self.assertFalse(self.db_path.exists())

            accepted = await client.call_tool("mem_session_summary", {"content": "Fixture"},
                                              meta={_CHAT_META: _CHAT_A})
            self.assertFalse(accepted.isError)
            before = self.db_path.read_bytes()
            for name, arguments in writes:
                self.assertTrue((await client.call_tool(name, arguments)).isError)
                self.assertEqual(self.db_path.read_bytes(), before)

    async def test_authenticated_http_without_chat_binding_ignores_chat_metadata(self):
        await self.start_server(_AUTH_FLAG, str(self.write_verifier(_TOKEN)))
        async with self.client({"Authorization": f"Bearer {_TOKEN}"}) as client:
            for chat in (_CHAT_A, _CHAT_B, None):
                result = await client.call_tool("mem_save", {"title": "Fixture", "content": "Same session"},
                                                meta={_CHAT_META: chat} if chat else None)
                self.assertFalse(result.isError, result.content)
            context = (await client.call_tool("mem_context", {})).structuredContent
        self.assertEqual(len(context["sessions"]), 1)
        self.assertEqual(len(context["observations"]), 3)
        session_id = context["sessions"][0]["id"]
        self.assertNotIn(session_id, (_CHAT_A, _CHAT_B))
        self.assertEqual({row["session_id"] for row in context["observations"]}, {session_id})

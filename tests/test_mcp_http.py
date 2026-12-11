import asyncio
import socket
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from menso import MemoryStore, SessionContext


_SERVER = Path(__file__).resolve().parents[1] / "mcp_server.py"


class McpHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="menso-mcp-http-")
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        project = root / "project"
        config = project / ".menso"
        config.mkdir(parents=True)
        (config / "config.json").write_text('{"project": "client-project"}', encoding="utf-8")
        self.db_path = root / "memory.sqlite3"

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/mcp"
        log_path = root / "server.log"
        with log_path.open("wb") as log:
            self.process = await asyncio.create_subprocess_exec(
                sys.executable, "-B", str(_SERVER),
                "--transport", "streamable-http", "--port", str(port),
                "--project-dir", str(project), "--database", str(self.db_path),
                cwd=root, stdout=log, stderr=log,
            )
        self.addAsyncCleanup(self.stop_server)
        try:
            async with asyncio.timeout(10):
                while True:
                    if self.process.returncode is not None:
                        self.fail(f"HTTP server exited during startup:\n{log_path.read_text()}")
                    try:
                        _, writer = await asyncio.open_connection("127.0.0.1", port)
                    except ConnectionRefusedError:
                        await asyncio.sleep(0.05)
                    else:
                        writer.close()
                        await writer.wait_closed()
                        break
        except TimeoutError:
            self.fail(f"HTTP server did not start:\n{log_path.read_text()}")

    async def stop_server(self):
        if self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=5)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()

    @asynccontextmanager
    async def client(self):
        async with httpx.AsyncClient(trust_env=False, timeout=10) as http:
            async with streamable_http_client(self.url, http_client=http) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=10)) as client:
                    await client.initialize()
                    yield client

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
            saved = await client.call_tool("mem_save", {"title": "Second", "content": "Same session"})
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

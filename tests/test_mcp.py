import asyncio
import os
import secrets
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from ringback.cli import share
from ringback.http import authenticated, load_key
from ringback.server import build_server

READ = {
    "list_projects",
    "list_sessions",
    "read_session",
    "list_files",
    "read_file",
    "git_status",
    "search_code",
}
WRITE = {"send_message", "spawn_agent", "interrupt_session"}


class KeyTests(unittest.TestCase):
    def test_generated_key_is_private_and_reusable(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            key = load_key()
            self.assertEqual(len(key), 64)
            self.assertEqual(key, load_key())
            path = Path(home) / ".config/ringback-mcp/api-key"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                load_key()


class LocalClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_read_only_omits_controls(self):
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "ringback.cli", "stdio", "--read-only"]
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            result = await client.list_tools()
            self.assertEqual({t.name for t in result.tools}, READ)
            result = await client.call_tool("list_projects", {})
            self.assertFalse(result.isError)
            self.assertIn("projects", result.structuredContent or {})


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = secrets.token_hex(32)
        mcp = build_server({"sample": Path.cwd()})
        self.app = authenticated(mcp.streamable_http_app(), self.key)

    async def test_header_boundaries(self):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8377"
        ) as client:
            for headers in [
                {},
                {"x-api-key": "guess"},
                {"authorization": "Bearer wrong"},
                {"x-api-key": self.key, "authorization": "Bearer wrong"},
                [("x-api-key", self.key), ("x-api-key", self.key)],
            ]:
                result = await client.post("/mcp", headers=headers)
                self.assertEqual(result.status_code, 401)
                self.assertNotIn(self.key, result.text)
            result = await client.get(
                "/mcp", headers={"origin": "https://example.net", "x-api-key": self.key}
            )
            self.assertEqual(result.status_code, 403)

    async def test_http_client_and_tunnel_preflight(self):
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp"
        server = uvicorn.Server(uvicorn.Config(self.app, log_level="error", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        self.fail("HTTP server stopped before binding")
                    await asyncio.sleep(0.01)
            with patch("ringback.cli.os.execlp") as launch:
                await asyncio.to_thread(share, port)
                self.assertIn("--http-host-header", launch.call_args.args)
                self.assertIn(f"127.0.0.1:{port}", launch.call_args.args)
            async with httpx.AsyncClient(headers={"x-api-key": self.key}, trust_env=False) as http:
                payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                headers = {"accept": "application/json, text/event-stream"}
                response = await http.post(
                    url, headers={**headers, "host": "example.net"}, json=payload
                )
                self.assertEqual(response.status_code, 421)
                response = await http.post(url, headers=headers, content=b"x" * 70000)
                self.assertEqual(response.status_code, 413)
            for auth in [{"x-api-key": self.key}, {"authorization": f"Bearer {self.key}"}]:
                async with (
                    httpx.AsyncClient(headers=auth, trust_env=False) as http,
                    streamable_http_client(url, http_client=http) as (read, write, _),
                    ClientSession(read, write) as client,
                ):
                    info = await client.initialize()
                    self.assertEqual(info.serverInfo.name, "Ringback")
                    tools = (await client.list_tools()).tools
                    self.assertEqual({t.name for t in tools}, READ | WRITE)
                    for tool in tools:
                        self.assertIsNotNone(tool.outputSchema)
                        self.assertEqual(
                            tool.annotations and tool.annotations.readOnlyHint, tool.name in READ
                        )
                    projects = await client.call_tool("list_projects", {})
                    self.assertFalse(projects.isError)
                    self.assertIn("sample", str(projects.structuredContent))
                    for name, args in [
                        ("read_file", {"project": "unknown", "path": "a"}),
                        ("read_session", {"session_id": "abc", "replies": 500}),
                        ("spawn_agent", {"project": "sample", "agent": "shell", "task": "echo hi"}),
                        ("spawn_agent", {"project": "unknown", "agent": "codex", "task": "hello"}),
                    ]:
                        error = await client.call_tool(name, args)
                        self.assertTrue(error.isError)
        finally:
            server.should_exit = True
            await task

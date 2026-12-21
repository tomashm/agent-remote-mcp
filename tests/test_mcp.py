import asyncio
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from test_direct import install_stubs

from agent_remote_mcp.http import Access, authenticated, load_key
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions
from agent_remote_mcp.sharing import check_local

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
    def test_keys_are_distinct_and_can_rotate_independently(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            keys = {access: load_key(access) for access in Access}
            self.assertEqual(len(set(keys.values())), 3)
            self.assertNotEqual(keys[Access.READ], load_key(Access.READ, rotate=True))
            self.assertEqual(keys[Access.CONTROL], load_key(Access.CONTROL))
            self.assertEqual(keys[Access.LOCAL], load_key())
            for access in Access:
                self.assertEqual(access.path.stat().st_mode & 0o777, 0o600)

    def test_generated_key_is_private_and_reusable(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            key = load_key()
            self.assertEqual(len(key), 64)
            self.assertEqual(key, load_key())
            path = Path(home) / ".config/agent-remote-mcp/api-key"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                load_key()


class ShutdownTests(unittest.TestCase):
    def test_sigterm_reaps_active_cli(self):
        with tempfile.TemporaryDirectory() as home, socket.socket() as sock:
            root = Path(home).resolve() / "sample"
            root.mkdir()
            env = {**install_stubs(root), "HOME": home}
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            command = [
                sys.executable,
                "-m",
                "agent_remote_mcp.cli",
                "serve",
                "--port",
                str(port),
                "--project",
                str(root),
            ]
            with subprocess.Popen(command, env=env, stderr=subprocess.DEVNULL) as server:
                try:
                    url = f"http://127.0.0.1:{port}/mcp"
                    with httpx.Client(trust_env=False) as http:
                        for _ in range(120):
                            try:
                                if http.get(url).status_code == 401:
                                    break
                            except httpx.ConnectError:
                                time.sleep(0.05)
                        else:
                            self.fail("Server did not start")
                        key = (Path(home) / ".config/agent-remote-mcp/api-key").read_text().strip()
                        response = http.post(
                            url,
                            headers={
                                "x-api-key": key,
                                "accept": "application/json, text/event-stream",
                            },
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {
                                    "name": "spawn_agent",
                                    "arguments": {
                                        "agent": "claude",
                                        "task": "busy",
                                        "project": root.name,
                                    },
                                },
                            },
                        )
                        self.assertEqual(
                            response.json()["result"]["structuredContent"]["state"], "working"
                        )
                    pid_file = root / "fixture.pid"
                    for _ in range(100):
                        if pid_file.exists() and pid_file.stat().st_size:
                            break
                        time.sleep(0.02)
                    pid = int(pid_file.read_text())
                    server.terminate()
                    self.assertEqual(server.wait(timeout=6), 0)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                finally:
                    if server.poll() is None:
                        server.kill()


class LocalClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_identical_tools_and_native_turns_across_adapters(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        env = install_stubs(root)
        (root / "home").mkdir()
        env.update(
            CMUX_SURFACE_ID="parent", HERDR_ENV="1", CODEX_HOME=str(root), HOME=str(root / "home")
        )
        for name, body in [
            ("cmux", 'echo \'{"sessions":[],"windows":[]}\''),
            ("herdr", 'echo \'{"result":{"agents":[]}}\''),
        ]:
            script = root / "bin" / name
            script.write_text("#!/bin/sh\n" + body + "\n")
            script.chmod(0o700)
        schema = None
        for adapter, agent in [(None, "claude"), ("cmux", "codex"), ("herdr", "agy")]:
            with self.subTest(adapter=adapter):
                args = ["-m", "agent_remote_mcp.cli", "stdio", "--project", str(root)]
                if adapter:
                    args.extend(["--adapter", adapter])
                params = StdioServerParameters(command=sys.executable, args=args, env=env)
                async with stdio_client(params) as streams, ClientSession(*streams) as client:
                    await client.initialize()
                    tools = (await client.list_tools()).tools
                    self.assertEqual({t.name for t in tools}, READ | WRITE)
                    if schema is None:
                        schema = tools
                    self.assertEqual(tools, schema)

                    async def call(name, **kwargs):
                        ans = await client.call_tool(name, kwargs)
                        self.assertFalse(ans.isError, ans.content)
                        assert ans.structuredContent is not None
                        return ans.structuredContent

                    async def completed(sid):
                        async with asyncio.timeout(6):
                            while True:
                                detail = await call("read_session", session_id=sid)
                                if detail["state"] != "working":
                                    return detail
                                await asyncio.sleep(0.02)

                    launch = await call("spawn_agent", project=root.name, agent=agent, task="test")
                    sid = launch["launch_id"]
                    self.assertEqual(sid, launch["id"])
                    self.assertFalse(launch["has_screen"])
                    self.assertEqual((await completed(sid))["state"], "idle")
                    await call("send_message", session_id=sid, text="continue")
                    self.assertEqual(
                        (await completed(sid))["replies"][-1]["text"], "continued continue"
                    )
                    rows = await call(
                        "list_sessions", project=root.name, agent=agent, previews=True
                    )
                    self.assertEqual(rows["warnings"], [])
                    self.assertEqual(rows["count"], 1)
                    self.assertEqual(rows["sessions"][0]["latest"]["text"], "continued continue")
                    await call("send_message", session_id=sid, text="busy")
                    self.assertTrue(
                        (await call("interrupt_session", session_id=sid))["interrupt_requested"]
                    )
                    self.assertEqual((await completed(sid))["state"], "interrupted")
                    for text in ["  ", "\x1b[1m", "enter\r"]:
                        answer = await client.call_tool(
                            "send_message", {"session_id": sid, "text": text}
                        )
                        self.assertTrue(answer.isError)

    async def test_stdio_read_only_omits_controls(self):
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "agent_remote_mcp.cli", "stdio", "--read-only"]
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
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"HOME": home}))
        self.key = load_key(Access.CONTROL)
        mcp = build_server(Sessions({"sample": Path.cwd()}))
        self.app = authenticated(mcp.streamable_http_app(), Access.CONTROL)

    async def test_control_server_denies_other_keys_and_revokes_immediately(self):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8377"
        ) as client:

            async def call(key):
                return await client.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {key}", "Origin": "https://claude.ai"},
                )

            for other in (load_key(), load_key(Access.READ), secrets.token_hex(32)):
                res = await call(other)
                self.assertEqual(res.status_code, 401)
                self.assertEqual(res.headers["cache-control"], "no-store")
            new = load_key(Access.CONTROL, rotate=True)
            self.assertEqual((await call(self.key)).status_code, 401)
            Access.CONTROL.path.chmod(0o644)
            self.assertEqual((await call(new)).status_code, 503)
            Access.CONTROL.path.unlink()
            self.assertEqual((await call(new)).status_code, 503)
            self.assertFalse(Access.CONTROL.path.exists())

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
            await asyncio.to_thread(check_local, port, Access.CONTROL)
            with self.assertRaises(ValueError):
                await asyncio.to_thread(check_local, port, Access.READ)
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
                    self.assertEqual(info.serverInfo.name, "Agent Remote MCP")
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

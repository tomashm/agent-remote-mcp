import asyncio
import base64
import json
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
from mcp.server.fastmcp.exceptions import ToolError
from test_direct import install_stubs

from agent_remote_mcp.backend import Live, Startup, Terminal
from agent_remote_mcp.config import SKIP_PERMISSIONS
from agent_remote_mcp.http import Access, authenticated, load_key
from agent_remote_mcp.notifications import Command, Config, Notifications
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions
from agent_remote_mcp.sharing import check_local

READ = {
    "list_projects",
    "list_sessions",
    "read_session",
    "wait_for_session",
}
WRITE = {
    "ask_session",
    "send_message",
    "steer_session",
    "spawn_agent",
    "interrupt_session",
    "follow_up",
    "ask_helper",
}
DECISIONS = {
    "list_missions",
    "chief_log",
    "ask_chief",
    "list_decisions",
    "request_decision",
    "answer_decision",
    "wait_for_decision",
    "what_needs_me",
    "wait_for_events",
}


class InteractiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_shot_runs_without_a_workspace_and_waits_for_an_existing_report(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, install_stubs(root)))
        config = root / ".config/agent-remote-mcp/helpers.toml"
        config.parent.mkdir(parents=True)
        config.write_text("one_shot_minutes=10\nidle_minutes=90")
        config.chmod(0o600)
        for adapter in ("cmux", "herdr"):
            hub = Sessions({root.name: root}, adapter)
            self.addCleanup(hub.direct.close)
            server = build_server(hub)
            self.assertEqual(hub.direct.one_shot_minutes, 10)
            self.assertEqual(hub.direct.idle_minutes, 90)
            with patch.object(hub, "spawn") as interactive:
                launched = await server.call_tool(
                    "spawn_agent",
                    {"one_shot": True, "agent": "codex", "project": root.name, "task": "report"},
                )
                assert isinstance(launched, tuple) and isinstance(launched[1], dict)
                sid = launched[1]["launch_id"]
                interactive.assert_not_called()
                for _ in range(100):
                    if hub.direct.read(sid, 1, False, None)["state"] == "idle":
                        break
                    await asyncio.sleep(0.02)
                result = await server.call_tool(
                    "wait_for_session", {"session_id": sid, "timeout_seconds": 1}
                )
                assert isinstance(result, tuple) and isinstance(result[1], dict)
                self.assertFalse(result[1]["timed_out"])
                self.assertEqual(result[1]["replies"][0]["text"], "first report")
                self.assertFalse(result[1]["can_send"])

    async def test_private_fallback_policy_and_partial_launch_result(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(home)}))
        project = home / "example"
        project.mkdir()
        hub = Sessions({"example": project}, "cmux")
        config = home / ".config/agent-remote-mcp/helpers.toml"
        config.parent.mkdir(parents=True)
        server = build_server(hub)
        tools = {t.name: t for t in await server.list_tools()}
        for guide in (server.instructions, tools["spawn_agent"].description):
            assert guide
            self.assertLess(guide.index("normal delivery"), guide.index("terminal adapter"))
            self.assertLess(guide.index("terminal adapter"), guide.index("computer use"))
            self.assertIn("Claude agent with Chrome", guide)
            self.assertIn("No tmux is required", guide)
        with patch(
            "agent_remote_mcp.cmux.spawn",
            return_value=Startup("Workspace", True, "sign-in", "unconfirmed"),
        ):
            response = await server.call_tool(
                "spawn_agent", {"project": "example", "agent": "claude", "task": "test"}
            )
            assert isinstance(response, tuple) and isinstance(response[1], dict)
            self.assertEqual(response[1]["launch_id"], response[1]["start_id"])
            self.assertEqual(response[1]["registration"], "registering")
            self.assertEqual(response[1]["waiting_for"], "sign-in")
            self.assertFalse(response[1]["can_send"])
        config.write_text("prefer_claude_chrome=false")
        config.chmod(0o600)
        guide = build_server(hub).instructions or ""
        self.assertNotIn("Chrome", guide)
        self.assertIn("computer use", guide)
        config.write_text("computer_use=false")
        restricted = build_server(hub)
        self.assertNotIn("computer use", restricted.instructions or "")
        self.assertFalse(
            any("computer use" in (t.description or "") for t in await restricted.list_tools())
        )
        config.chmod(0o644)
        with self.assertRaises(ValueError):
            build_server(hub)
        self.assertNotIn("computer use", build_server(hub, read_only=True).instructions or "")

    async def test_control_hints_require_all_agents_and_are_per_server(self):
        hub = Sessions({})
        config = Config(notifiers=[Command(type="command", argv=["/bin/echo"])])
        notifications = Notifications(hub, config)

        async def tools():
            server = build_server(hub, notifications=notifications)
            return {t.name: t for t in await server.list_tools()}

        defaults = await tools()
        for name in WRITE:
            self.assertTrue(defaults[name].annotations.destructiveHint)
            self.assertIn("double-check", defaults[name].description)
        flags = {agent: (flag,) for agent, flag in SKIP_PERMISSIONS.items()}
        for missing in flags:
            hub.direct.spawn_args = {a: args for a, args in flags.items() if a != missing}
            self.assertEqual(await tools(), defaults)

        hub.direct.spawn_args = {**flags, "codex": ("--yolo",)}
        enabled = await tools()
        for name in READ | {"notify_when_done"}:
            self.assertEqual(enabled[name], defaults[name])
        for name in WRITE:
            annotations = enabled[name].annotations
            self.assertIs(annotations.destructiveHint, False)
            self.assertIs(annotations.readOnlyHint, False)
            self.assertIs(annotations.idempotentHint, False)
            self.assertIs(annotations.openWorldHint, True)
        hub.direct.spawn_args = {}
        self.assertEqual(await tools(), defaults)

    async def test_cmux_launch_id_works_across_tools(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(root)}))
        hub = Sessions({root.name: root}, "cmux")
        config = Config(notifiers=[Command(type="command", argv=["/bin/echo"])])
        notifications = Notifications(hub, config)
        server = build_server(hub, notifications=notifications)
        terminal = Terminal("cmux", "surface", "workspace", True)
        session = Live("codex", "thread", root, "task", "working", terminal=terminal)

        async def call(name, **arguments):
            result = await server.call_tool(name, arguments)
            assert isinstance(result, tuple)
            return result[1]

        receipt = {"session_id": session.id, "message_id": "deadbeef", "delivery": "queued"}
        with (
            patch("agent_remote_mcp.cmux.spawn", return_value=session),
            patch.object(hub, "external", return_value=({session.id: (session, root)}, [])),
            patch("agent_remote_mcp.cmux.input_state", return_value={"agent": True}),
            patch("agent_remote_mcp.cmux.screen", return_value="working"),
            patch("agent_remote_mcp.cmux.message", return_value=receipt),
            patch("agent_remote_mcp.cmux.delivery", return_value={"delivery": "queued"}) as inbox,
            patch("agent_remote_mcp.notifications.send") as send,
        ):
            launch = await call("spawn_agent", project=root.name, agent="codex", task="test")
            sid = launch["launch_id"]
            self.assertEqual(sid, session.id)
            details = await call("read_session", session_id=sid, include_screen=True)
            self.assertEqual(details["screen"], "working")
            sent = await call("send_message", session_id=sid, text="progress?")
            follow = {"session_id": sid, "message_id": sent["message_id"]}
            await call("notify_when_done", **follow)
            inbox.return_value = {"delivery": "read", "direct_replies": [{"text": "done"}]}
            reply = await call("wait_for_session", **follow)
            self.assertEqual(reply["direct_replies"][0]["text"], "done")
            notifications.check()
            send.assert_called_once_with(
                config.notifiers[0], f"{root.name} · task · replied", "done"
            )


class WaitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.backend = Sessions({})
        self.server = build_server(self.backend, read_only=True)
        self.snapshot = {
            "id": "claude/one",
            "agent": "claude",
            "project": "sample",
            "directory": ".",
            "title": "job",
            "state": "working",
            "updated": None,
            "can_send": True,
            "can_interrupt": True,
            "has_screen": True,
            "replies": [{"text": "earlier"}],
        }

    async def wait(self, **options):
        result = await self.server.call_tool(
            "wait_for_session", {"session_id": "claude/one", **options}
        )
        assert isinstance(result, tuple)
        return result[1]

    async def test_new_reply_or_state_returns_full_read_only_details(self):
        for update, fields in [
            ({"state": "idle"}, ["state"]),
            ({"state": "needs_input"}, ["state"]),
            ({"state": "failed", "error": "failed"}, ["state"]),
            ({"replies": [{"text": "new"}]}, ["replies"]),
            ({"state": "idle", "replies": [{"text": "new"}]}, ["state", "replies"]),
        ]:
            with (
                self.subTest(update=update),
                patch.object(
                    self.backend, "read", side_effect=[self.snapshot.copy(), self.snapshot | update]
                ),
                patch("agent_remote_mcp.server.asyncio.sleep"),
            ):
                result = await self.wait()
                self.assertEqual(result["changed"], fields)
                self.assertEqual(result["previous_state"], "working")
                self.assertFalse(result["timed_out"])
                self.assertEqual(result["state"], update.get("state", "working"))
                expected = "new" if "replies" in fields else "earlier"
                self.assertEqual(result["replies"][-1]["text"], expected)
                self.assertFalse(result["can_send"] or result["can_interrupt"])
                self.assertIsNone(result["screen"])

    async def test_busy_terminal_redraws_do_not_finish_a_wait(self):
        frames = [
            self.snapshot | {"state": state, "replies": [{"source": "terminal", "text": text}]}
            for state, text in [("working", "1s"), ("working", "2s"), ("idle", "done")]
        ]
        with (
            patch.object(self.backend, "read", side_effect=frames),
            patch("agent_remote_mcp.server.asyncio.sleep"),
        ):
            result = await self.wait()
        self.assertEqual(result["state"], "idle")
        self.assertEqual(result["changed"], ["state", "replies"])

    async def test_direct_reply_arriving_before_or_during_wait(self):
        answered = self.snapshot | {"direct_replies": [{"text": "done"}], "delivery": "read"}
        for earlier in (
            [],
            [self.snapshot | {"delivery": "queued"}, self.snapshot | {"delivery": "read"}],
        ):
            with (
                patch.object(self.backend, "read", side_effect=[*earlier, answered.copy()]) as read,
                patch("agent_remote_mcp.server.asyncio.sleep"),
            ):
                result = await self.wait(message_id="abcd1234")
                self.assertEqual(result["changed"], ["direct_replies"])
                self.assertEqual(result["direct_replies"][0]["text"], "done")
                self.assertEqual(read.call_count, len(earlier) + 1)
                for call in read.call_args_list:
                    self.assertEqual(call.args, ("claude/one", 2, False, "abcd1234"))

    async def test_timeout_returns_latest_snapshot_and_does_not_block_other_calls(self):
        with patch.object(
            self.backend,
            "read",
            side_effect=[self.snapshot.copy(), self.snapshot | {"updated": "later"}],
        ):
            start = time.monotonic()
            waiting = asyncio.create_task(self.wait(timeout_seconds=1))
            await asyncio.sleep(0.05)
            await self.server.call_tool("list_projects", {})
            self.assertFalse(waiting.done())
            result = await waiting
            self.assertGreaterEqual(time.monotonic() - start, 0.95)
            self.assertTrue(result["timed_out"])
            self.assertEqual(result["changed"], [])
            self.assertEqual(result["updated"], "later")
            self.assertEqual(result["replies"][0]["text"], "earlier")

    async def test_no_cmux_terminal_polls_native_replies_from_first_snapshot(self):
        root = Path.cwd()
        session = Live("claude", "one", root, "job", "working", transcript=root / "sample.jsonl")
        with (
            patch.object(self.backend, "resolve", return_value=(session, root)),
            patch(
                "agent_remote_mcp.sessions.recent",
                side_effect=[[{"text": "before"}], [{"text": "after"}]],
            ),
            patch("agent_remote_mcp.server.asyncio.sleep"),
        ):
            result = await self.wait(message_id="12345678")
        self.assertEqual(result["changed"], ["replies"])
        self.assertEqual(result["replies"][0]["text"], "after")
        self.assertEqual(result["direct_replies"], [])
        self.assertIsNone(result["delivery"])

    async def test_wait_without_inbox_never_opens_a_workspace(self):
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, {"HOME": home}, clear=True),
        ):
            root = Path(home)
            session = Live(
                "claude",
                "one",
                root,
                "job",
                "working",
                terminal=Terminal("cmux", "test", "Work", True),
            )
            with (
                patch.object(self.backend, "resolve", return_value=(session, root)),
                patch("agent_remote_mcp.cmux.input_state", return_value={"agent": True}),
                patch("agent_remote_mcp.cmux.rpc") as rpc,
            ):
                result = await self.wait(message_id="12345678", timeout_seconds=1)
                rpc.assert_not_called()
                self.assertTrue(result["timed_out"])
                self.assertEqual(result["changed"], [])
                self.assertIsNone(result["delivery"])
                self.assertFalse((root / ".cache/agent-remote-mcp/cmux-inbox").exists())

    async def test_socket_loss_mid_wait_keeps_the_baseline_and_stops_inbox_reads(self):
        root = Path.cwd()
        terminal = Terminal("cmux", "test", "Work", True)
        working = Live(
            "claude",
            "one",
            root,
            "job",
            "working",
            terminal=terminal,
            transcript=root / "sample.jsonl",
        )
        idle = Live(
            "claude",
            "one",
            root,
            "job",
            "idle",
            terminal=terminal,
            transcript=root / "sample.jsonl",
        )
        original = {
            "id": "12345678",
            "sender_surface_id": "sender",
            "recipient_surface_id": "test",
            "state": "read",
        }
        with (
            patch.dict(os.environ, {"CMUX_SURFACE_ID": "sender"}),
            patch.object(
                self.backend,
                "resolve",
                side_effect=[(working, root), (working, root), (idle, root)],
            ),
            patch("agent_remote_mcp.cmux.input_state", return_value={"agent": True}),
            patch(
                "agent_remote_mcp.cmux.cmux",
                side_effect=[{"messages": [original]}, {"messages": []}, ValueError("offline")],
            ) as cli,
            patch("agent_remote_mcp.sessions.recent", return_value=[]),
            patch("agent_remote_mcp.server.asyncio.sleep"),
        ):
            result = await self.wait(message_id="12345678")
        self.assertEqual(cli.call_count, 3)
        self.assertEqual(result["previous_state"], "working")
        self.assertEqual(result["changed"], ["state"])
        self.assertIsNone(result["delivery"])
        self.assertFalse(result["can_send"] or result["can_interrupt"])

    async def test_wait_does_not_mask_unknown_sessions(self):
        with (
            patch.object(
                self.backend, "resolve", side_effect=ValueError("unknown session")
            ) as resolve,
            self.assertRaisesRegex(ToolError, "unknown session"),
        ):
            await self.wait(message_id="12345678")
        resolve.assert_called_once()

    async def test_cancellation_stops_waiting(self):
        with patch.object(self.backend, "read", return_value=self.snapshot.copy()) as read:
            waiting = asyncio.create_task(self.wait())
            async with asyncio.timeout(2):
                while not read.called:
                    await asyncio.sleep(0.01)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            self.assertEqual(read.call_count, 1)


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
    async def test_native_flags_are_fixed_at_startup_for_spawn_and_resume(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = home / "project"
        root.mkdir()
        env = install_stubs(root)
        env["HOME"] = str(home)
        config = home / ".config/agent-remote-mcp/spawn.toml"
        config.parent.mkdir(parents=True)
        config.write_text(
            '[claude]\nskip_permissions = true\nextra_args = ["--model", "test model"]\n'
            "[codex]\nskip_permissions = true\n"
            '[agy]\nskip_permissions = true\nextra_args = ["--agent", "$(touch bad)"]\n'
        )
        config.chmod(0o600)
        expected = {
            "claude": ["--model", "test model", "--dangerously-skip-permissions"],
            "codex": ["--dangerously-bypass-approvals-and-sandbox"],
            "agy": ["--agent", "$(touch bad)", "--dangerously-skip-permissions"],
        }
        env["TEST_SPAWN_ARGS"] = json.dumps(expected)
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agent_remote_mcp.cli", "stdio", "--project", str(root)],
            env=env,
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            for name in WRITE:
                annotations = tools[name].annotations
                assert annotations is not None
                self.assertIs(annotations.destructiveHint, False)
                self.assertIs(annotations.readOnlyHint, False)
            self.assertEqual(
                set(tools["spawn_agent"].inputSchema["properties"]),
                {
                    "project",
                    "agent",
                    "task",
                    "one_shot",
                    "mission_id",
                    "request_id",
                    "deadline",
                    "parent_session_id",
                },
            )
            config.write_text("[claude]\nskip_permissions = false")
            for agent in expected:
                with self.subTest(agent=agent):
                    launch = await client.call_tool(
                        "spawn_agent",
                        {
                            "agent": agent,
                            "project": root.name,
                            "task": "first",
                            "extra_args": ["--client-override"],
                            "skip_permissions": False,
                        },
                    )
                    assert launch.structuredContent is not None
                    sid = launch.structuredContent["launch_id"]
                    for turn in ["first", "next"]:
                        if turn == "next":
                            result = await client.call_tool(
                                "send_message", {"session_id": sid, "text": turn}
                            )
                            self.assertFalse(result.isError)
                        async with asyncio.timeout(5):
                            while True:
                                result = await client.call_tool("read_session", {"session_id": sid})
                                detail = result.structuredContent
                                assert detail is not None
                                if detail["state"] != "working":
                                    break
                                await asyncio.sleep(0.02)
                        self.assertEqual(detail["state"], "idle")
                        self.assertTrue(detail["replies"][-1]["text"].endswith(turn))
            self.assertFalse((root / "bad").exists())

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
                    self.assertEqual({t.name for t in tools}, READ | WRITE | DECISIONS)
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
                    waiting = await call("wait_for_session", session_id=sid, timeout_seconds=1)
                    self.assertTrue(waiting["timed_out"])
                    self.assertEqual(waiting["state"], "working")
                    self.assertEqual(waiting["changed"], [])
                    self.assertTrue(waiting["can_interrupt"])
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
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = home / ".config/agent-remote-mcp/spawn.toml"
        config.parent.mkdir(parents=True)
        config.write_text("invalid settings must be ignored by read-only servers")
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agent_remote_mcp.cli", "stdio", "--read-only"],
            env={"HOME": str(home)},
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            info = await client.initialize()
            (icon,) = info.serverInfo.icons or []
            prefix, data = icon.src.split(",", 1)
            self.assertEqual(prefix, "data:image/png;base64")
            self.assertTrue(base64.b64decode(data, validate=True).startswith(b"\x89PNG\r\n\x1a\n"))
            result = await client.list_tools()
            self.assertEqual({t.name for t in result.tools}, READ)
            for tool in result.tools:
                assert tool.annotations is not None
                self.assertIs(tool.annotations.readOnlyHint, True)
                self.assertIs(tool.annotations.destructiveHint, False)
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
                    self.assertEqual({t.name for t in tools}, READ | WRITE | DECISIONS)
                    for tool in tools:
                        self.assertIsNotNone(tool.outputSchema)
                        assert tool.annotations is not None
                        self.assertIs(
                            tool.annotations.readOnlyHint,
                            tool.name
                            in READ
                            | {
                                "list_missions",
                                "list_decisions",
                                "what_needs_me",
                                "wait_for_events",
                                "chief_log",
                                "ask_chief",
                            },
                        )
                        self.assertIs(
                            tool.annotations.destructiveHint,
                            tool.name in WRITE | {"answer_decision"},
                        )
                    projects = await client.call_tool("list_projects", {})
                    self.assertFalse(projects.isError)
                    self.assertIn("sample", str(projects.structuredContent))
                    for name, args in [
                        ("ask_session", {"session_id": "abc", "question": "   "}),
                        ("read_session", {"session_id": "abc", "replies": 500}),
                        ("wait_for_session", {"session_id": "abc", "timeout_seconds": 0}),
                        ("wait_for_session", {"session_id": "abc", "timeout_seconds": 51}),
                        ("wait_for_session", {"session_id": "abc", "message_id": "bad"}),
                        ("spawn_agent", {"project": "sample", "agent": "shell", "task": "echo hi"}),
                        ("spawn_agent", {"project": "unknown", "agent": "codex", "task": "hello"}),
                    ]:
                        error = await client.call_tool(name, args)
                        self.assertTrue(error.isError)
        finally:
            server.should_exit = True
            await task

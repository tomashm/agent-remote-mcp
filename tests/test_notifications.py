import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from test_direct import install_stubs

from agent_remote_mcp.notifications import (
    Command,
    Config,
    Notifications,
    alert,
    load_config,
    post,
    send,
)
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        self.path = self.root / ".config/agent-remote-mcp/notifications.toml"
        self.path.parent.mkdir(parents=True)

    def test_private_configuration_only(self):
        self.assertIsNone(load_config())
        body = '[[notifiers]]\ntype = "command"\nargv = ["/bin/echo", "{title}"]\n'
        self.path.write_text(body)
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            load_config()
        self.path.chmod(0o600)
        config = load_config()
        assert config is not None
        self.assertFalse(config.notify_on_input)
        self.assertEqual(len(config.notifiers), 1)
        self.path.write_text("enabled = false\n" + body)
        self.assertIsNone(load_config())
        self.path.write_text(body.replace("/bin/echo", "echo"))
        with self.assertRaisesRegex(ValueError, "Invalid notifications"):
            load_config()
        self.path.write_text('[[notifiers]]\ntype="pushover"\napp_token="private-token"')
        with self.assertRaisesRegex(ValueError, "Invalid notifications") as error:
            load_config()
        self.assertNotIn("private-token", str(error.exception))
        other = self.path.rename(self.root / "other")
        self.path.symlink_to(other)
        with self.assertRaises(OSError):
            load_config()

    def test_command_treats_output_as_data(self):
        result = self.root / "alert"
        marker = self.root / "never"
        script = self.root / "record.py"
        script.write_text(
            "import sys,json\nfrom pathlib import Path\n"
            "Path(sys.argv[1]).write_text(json.dumps([sys.argv[2:],sys.stdin.read()]))"
        )
        cmd = Command(
            type="command",
            argv=[sys.executable, str(script), str(result), "{title}", "{message}"],
            stdin="Alert: {message}",
        )
        title = 'hello "world"'
        text = f"$(touch {marker}) {{title}}; exit"
        send(cmd, title, text)
        self.assertFalse(marker.exists())
        self.assertEqual(json.loads(result.read_text()), [[title, text], "Alert: " + text])

    def test_only_one_command_can_accept_immediate_alerts(self):
        body = '[[notifiers]]\ntype = "command"\nargv = ["/bin/echo"]\nallow_manual = true\n'
        self.path.write_text(body)
        self.path.chmod(0o600)
        self.assertIsNotNone(load_config())
        for invalid in (
            body * 2,
            body.replace("true", '"yes"'),
            '[[notifiers]]\ntype="webhook"\nurl="https://example.com"\nallow_manual=true',
        ):
            self.path.write_text(invalid)
            with self.assertRaisesRegex(ValueError, "Invalid notifications"):
                load_config()

    def test_multiple_destinations_and_private_errors(self):
        settings = Config.model_validate(
            {
                "notifiers": [
                    {"type": "pushover", "user_key": "test-user", "app_token": "test-token"},
                    {
                        "type": "ntfy",
                        "server_url": "https://notify.example.com",
                        "topic": "tasks",
                        "token": "test-key",
                    },
                    {"type": "webhook", "url": "https://example.com/event"},
                ]
            }
        )
        service = Notifications(Sessions({}), settings)
        with (
            patch("agent_remote_mcp.notifications.HTTPSConnection") as conn,
            redirect_stderr(StringIO()) as log,
        ):
            response = conn.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"status":0}'
            service.deliver(
                {
                    "state": "idle",
                    "title": "private project",
                    "replies": [{"text": "private reply"}],
                }
            )
            calls = conn.return_value.request.call_args_list
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[0].args[:2], ("POST", "/1/messages.json"))
            self.assertEqual(json.loads(calls[0].args[2])["user"], "test-user")
            self.assertEqual(json.loads(calls[0].args[2])["token"], "test-token")
            self.assertEqual(json.loads(calls[1].args[2])["topic"], "tasks")
            self.assertEqual(calls[1].args[3]["Authorization"], "Bearer test-key")
            self.assertEqual(calls[2].args[1], "/event")
            self.assertEqual(
                json.loads(calls[2].args[2]),
                {"title": "private project · idle", "message": "private reply"},
            )
            self.assertEqual(log.getvalue().strip(), "Notification failed (pushover).")

    def test_remote_plaintext_and_redirects_rejected(self):
        with self.assertRaises(ValueError):
            post("http://example.com/", {})
        with patch("agent_remote_mcp.notifications.HTTPSConnection") as conn:
            conn.return_value.getresponse.return_value.status = 302
            with self.assertRaises(ValueError):
                post("https://example.com/", {})
            conn.return_value.request.assert_called_once()

    def test_bounded_excerpt_without_terminal_text(self):
        row = {
            "title": "one\ntwo",
            "state": "idle",
            "replies": [{"text": "sensitive", "source": "terminal"}],
        }
        self.assertEqual(alert(row), ("one two · idle", "idle"))
        self.assertEqual(alert(row | {"replies": [{"text": "x" * 400}]})[1], "x" * 240)
        self.assertEqual(alert(row | {"state": "failed", "error": "failure"})[1], "failure")


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.backend = Sessions({})
        self.read = self.enterContext(patch.object(self.backend, "read"))
        self.send = self.enterContext(patch("agent_remote_mcp.notifications.send"))
        self.config = Config(notifiers=[Command(type="command", argv=["/bin/echo"])])
        self.service = Notifications(self.backend, self.config)
        self.detail = {
            "id": "one",
            "title": "task",
            "state": "working",
            "replies": [{"text": "answer"}],
        }
        self.read.return_value = self.detail

    def test_overlapping_requests_share_one_push_with_project_context(self):
        self.service.watch("one", None)
        self.service.watch("one", "ab12cd34")
        self.read.return_value = self.detail | {"state": "idle", "project": "example"}
        self.service.check()
        self.send.assert_called_once_with(
            self.config.notifiers[0], "example · task · idle", "answer"
        )
        self.assertFalse(self.service.watches)

    def test_manual_reply_only_suppresses_the_current_watch(self):
        self.service.manual = Command(type="command", argv=["/bin/echo"], allow_manual=True)
        self.service.watch("one", None)
        self.service.notify_user("answer", "Review", project="example", session_id="one")
        self.read.return_value = self.detail | {"state": "idle"}
        self.service.check()
        self.send.assert_called_once()
        self.read.return_value = self.detail
        self.service.watch("one", None)
        self.read.return_value = self.detail | {"state": "idle"}
        self.service.check()
        self.assertEqual(self.send.call_count, 2)

    def test_fast_completion_before_watch_or_between_polls(self):
        self.read.return_value = self.detail | {"state": "idle"}
        self.service.remember_start("one")
        result = self.service.watch("one", None)
        self.assertIn("No automatic client", result["notification_hint"])
        self.service.check()
        self.send.assert_called_once()
        self.send.reset_mock()
        self.service.watch("one", None)
        self.service.check()
        self.send.assert_not_called()
        self.read.return_value["replies"] = [{"source": "terminal", "text": "redraw"}]
        self.service.check()
        self.send.assert_not_called()
        self.read.return_value["replies"] = [{"text": "fast reply"}]
        self.service.check()
        self.send.assert_called_once_with(self.config.notifiers[0], "task · idle", "fast reply")

    def test_failed_notification_retries_the_original_result_only(self):
        self.service.watch("one", None)
        self.send.side_effect = [OSError("temporary"), None]
        self.read.return_value = self.detail | {"state": "idle"}
        with redirect_stderr(StringIO()):
            self.service.check()
        self.assertTrue(self.service.watches)
        self.read.side_effect = AssertionError("Do not switch turns on retry")
        self.service.check()
        self.service.check()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        self.assertFalse(self.service.watches)

    def test_idle_watch_waits_for_work_and_fires_once(self):
        self.read.return_value = self.detail | {"state": "idle"}
        self.service.watch("one", None)
        self.service.check()
        self.send.assert_not_called()
        self.read.return_value = self.detail
        self.service.check()
        self.service.watch("one", None)
        self.read.return_value = self.detail | {"state": "idle"}
        self.service.check()
        self.service.check()
        self.send.assert_called_once_with(self.config.notifiers[0], "task · idle", "answer")

    def test_queued_message_ignores_other_work_then_uses_matching_reply(self):
        self.read.return_value = self.detail | {"delivery": "queued"}
        self.service.watch("one", "AB12CD34")
        self.read.return_value = self.detail | {"state": "idle", "delivery": "read"}
        self.service.check()
        self.send.assert_not_called()
        self.read.return_value = self.detail | {
            "direct_replies": [{"text": "direct answer"}, {"text": "older"}]
        }
        self.service.check()
        self.read.assert_called_with("one", 1, False, "ab12cd34")
        self.send.assert_called_once_with(
            self.config.notifiers[0], "task · replied", "direct answer"
        )

    def test_delivered_message_finishes_without_explicit_reply(self):
        self.read.return_value = self.detail | {"delivery": "delivered"}
        self.service.watch("one", "ab12cd34")
        self.read.return_value = self.detail | {"state": "idle", "delivery": "read"}
        self.service.check()
        self.send.assert_called_once_with(self.config.notifiers[0], "task · idle", "answer")

    def test_failed_delivery_does_not_forward_unrelated_reply(self):
        self.read.return_value = self.detail | {"delivery": "failed"}
        self.service.watch("one", "ab12cd34")
        self.service.check()
        self.send.assert_called_once_with(
            self.config.notifiers[0], "task · failed", "Message delivery failed."
        )

    def test_missing_session_is_dropped_after_transient_failures(self):
        self.service.watch("one", None)
        self.read.side_effect = ValueError("unavailable")
        with redirect_stderr(StringIO()):
            self.service.check()
            self.service.check()
            self.assertTrue(self.service.watches)
            self.service.check()
        self.assertFalse(self.service.watches)
        self.send.assert_not_called()

    def test_failed_and_interrupted(self):
        for state in ("failed", "interrupted"):
            self.read.return_value = self.detail
            self.service.watch("one", None)
            self.read.return_value = self.detail | {"state": state}
            self.service.check()
            self.assertFalse(self.service.watches)
        self.send.assert_called_once_with(self.config.notifiers[0], "task · failed", "answer")

    def test_input_alert_not_duplicated(self):
        self.config.notify_on_input = True
        self.service.watch("one", None)
        self.read.return_value = self.detail | {"state": "needs_input"}
        with patch.object(
            self.backend, "list_sessions", return_value=([self.read.return_value], [])
        ) as listing:
            self.service.check()
            self.service.check()
            self.send.assert_called_once()
            listing.return_value = ([self.detail], ["other adapter offline"])
            self.service.check()
            listing.return_value = ([self.read.return_value], [])
            self.service.check()
            self.assertEqual(self.send.call_count, 2)

    def test_unknown_session_is_never_watched(self):
        self.read.side_effect = ValueError("no session")
        with self.assertRaises(ValueError):
            self.service.watch("missing", None)
        self.assertFalse(self.service.watches)

    def test_disabled_and_read_only_omit_tool(self):
        manual = Command(type="command", argv=["/bin/echo"], allow_manual=True)
        enabled = Notifications(self.backend, Config(notifiers=[manual]))
        for server in (
            build_server(self.backend),
            build_server(self.backend, read_only=True, notifications=enabled),
        ):
            names = {t.name for t in asyncio.run(server.list_tools())}
            self.assertFalse(names & {"notify_when_done", "notify_user"})
        server = build_server(self.backend, notifications=self.service)
        self.assertNotIn("notify_user", [t.name for t in asyncio.run(server.list_tools())])


class NotificationMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_immediate_alert_only_runs_the_selected_command(self):
        backend = Sessions({})
        command = Command(type="command", argv=["/bin/echo", "{title}"], allow_manual=True)
        config = Config(notifiers=[Command(type="command", argv=["/bin/false"]), command])
        service = Notifications(backend, config)
        server = build_server(backend, notifications=service)
        tools = {tool.name: tool for tool in await server.list_tools()}
        manual = tools["notify_user"]
        self.assertEqual(set(manual.inputSchema["properties"]), {"message", "title", "session_id"})
        self.assertEqual(manual.annotations, tools["notify_when_done"].annotations)
        with (
            patch("agent_remote_mcp.notifications.send") as send,
            redirect_stderr(StringIO()) as log,
        ):
            for bad in (
                {"message": " "},
                {"message": "x" * 1001},
                {"message": "a\x00b"},
                {"message": "hello", "title": "line\nbreak"},
            ):
                with self.assertRaises(ToolError):
                    await server.call_tool("notify_user", bad)
            send.assert_not_called()
            result = await server.call_tool("notify_user", {"message": "example text"})
            assert isinstance(result, tuple)
            self.assertEqual(result[1], {"command_completed": True})
            send.assert_called_once_with(command, "Agent Remote MCP", "example text")
            self.assertFalse(service.watches)
            for error in (
                subprocess.CalledProcessError(2, "private argv"),
                subprocess.TimeoutExpired("private argv", 10),
            ):
                send.side_effect = error
                with self.assertRaisesRegex(ToolError, "failed") as failure:
                    await server.call_tool(
                        "notify_user", {"title": "example title", "message": "example text"}
                    )
                self.assertNotIn("private argv", str(failure.exception))
        lines = log.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        for line, result_text in zip(lines, ("completed", "failed", "failed"), strict=True):
            self.assertRegex(line, rf"^\S+T\S+ notify_user {result_text}$")

    async def test_watch_survives_tool_return_and_fires_on_native_completion(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = home / "project"
        root.mkdir()
        env = install_stubs(root)
        env["HOME"] = str(home)
        script = root / "bin" / "claude"
        script.write_text(
            f"#!{sys.executable}\nimport time,json\nfrom pathlib import Path\n"
            "while not Path('finish').exists(): time.sleep(.02)\n"
            "print(json.dumps(dict(session_id='unit-id',result='all done')))"
        )
        receipt = home / "receipt"
        path = home / ".config/agent-remote-mcp/notifications.toml"
        path.parent.mkdir(parents=True)
        args = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.stdin.read())",
            str(receipt),
        ]
        path.write_text('[[notifiers]]\ntype="command"\nargv=' + json.dumps(args))
        path.chmod(0o600)
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agent_remote_mcp.cli", "stdio", "--project", str(root)],
            env=env,
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            info = await client.initialize()
            self.assertIn("do not announce", info.instructions or "")
            tools = {t.name: t for t in (await client.list_tools()).tools}
            self.assertIn("Do not announce", tools["send_message"].description or "")
            notify = tools["notify_when_done"]
            assert notify.annotations is not None
            self.assertIs(notify.annotations.readOnlyHint, False)
            self.assertIs(notify.annotations.openWorldHint, True)
            self.assertEqual(set(notify.inputSchema["properties"]), {"session_id", "message_id"})
            result = await client.call_tool(
                "spawn_agent", {"agent": "claude", "task": "test", "project": "project"}
            )
            assert result.structuredContent is not None
            self.assertIn("session_id=launch_id", result.structuredContent["notification_hint"])
            self.assertIn("notify_when_done", result.structuredContent["notification_hint"])
            response = await client.call_tool(
                "notify_when_done", {"session_id": result.structuredContent["launch_id"]}
            )
            self.assertFalse(response.isError)
            self.assertFalse(receipt.exists())
            (root / "finish").touch()
            async with asyncio.timeout(10):
                while not receipt.exists() or not receipt.stat().st_size:
                    await asyncio.sleep(0.1)
            self.assertEqual(receipt.read_text(), "all done")

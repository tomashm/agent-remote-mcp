import base64
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from mcp.server.fastmcp.exceptions import ToolError

from agent_remote_mcp import hooks
from agent_remote_mcp.backend import Live, Terminal, timestamp
from agent_remote_mcp.decisions import database
from agent_remote_mcp.notifications import Command, Config, Notifications
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions


class PermissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(home)))
        self.root = home / "example"
        self.root.mkdir()
        self.path = home / ".cmuxterm/events.jsonl"
        self.path.parent.mkdir()
        self.uid = str(uuid4())
        self.s = Live(
            "claude",
            self.uid,
            self.root,
            "Sensitive title",
            "idle",
            terminal=Terminal("cmux", "tab", "workspace", True),
        )
        self.hub = Sessions({"example": self.root}, "cmux")
        self.enterContext(
            patch.object(self.hub, "external", return_value=({self.s.id: (self.s, self.root)}, []))
        )
        self.enterContext(
            patch(
                "agent_remote_mcp.cmux.input_state",
                return_value={"state": "draft", "agent": True, "blocks_typing": True},
            )
        )
        self.enterContext(patch("agent_remote_mcp.cmux.run", return_value="❯ Sensitive draft"))
        self.send = self.enterContext(patch("agent_remote_mcp.notifications.send"))
        self.log = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        self.start()
        self.addCleanup(self.hub.direct.close)

    def start(self, enabled=True):
        config = Config(
            notifiers=[Command(type="command", argv=["/bin/echo"], allow_manual=True)],
            notify_on_attention=enabled,
        )
        self.alerts = Notifications(self.hub, config)
        self.server = build_server(self.hub, notifications=self.alerts)

    def emit(self, event="PermissionRequest", phase="received", age=80):
        key = "cmux-feed-v1:" + ":".join(
            base64.b64encode(v.encode()).decode() for v in ("claude", self.uid)
        )
        payload = {
            "session_id": key,
            "phase": phase,
            "hook_event_name": event,
            "cwd": str(self.root),
            "tool_name": "Bash",
            "tool_input": "Sensitive arguments",
        }
        with self.path.open("a") as f:
            print(
                json.dumps(
                    {
                        "name": "agent.hook." + event,
                        "payload": payload,
                        "occurred_at": timestamp(time.time() - age),
                    }
                ),
                file=f,
            )

    async def call(self, name, **kwargs):
        result = await self.server.call_tool(name, kwargs)
        assert isinstance(result, tuple)
        return result[1]

    async def test_authoritative_event_survives_draft_hook_completion_and_restart(self):
        self.emit()
        self.emit(phase="completed", age=20)
        self.alerts.check()
        self.start()
        self.alerts.check()
        self.send.assert_called_once()
        (item,) = (await self.call("what_needs_me"))["items"]
        self.assertEqual(item["kind"], "permission")
        self.assertEqual(item["notification"], "command_completed")
        self.assertGreaterEqual(item["age_seconds"], 79)
        self.assertIn("shell command", item["question"])
        self.assertNotIn("Sensitive", str(item) + str(self.send.call_args) + self.log.getvalue())
        info = await self.call("read_session", session_id=self.s.id, include_screen=True)
        self.assertEqual(info["recovery"]["observed_state"], "needs_input")
        self.assertIsNone(info["screen"])
        self.assertFalse(info["can_send"] or info["can_interrupt"])
        with patch.object(self.hub, "send") as send, patch.object(self.hub, "interrupt") as stop:
            for name, extra in [("send_message", {"text": "ok"}), ("interrupt_session", {})]:
                with self.assertRaises(ToolError):
                    await self.call(name, session_id=self.s.id, **extra)
            send.assert_not_called()
            stop.assert_not_called()
        self.emit("UserPromptSubmit", age=10)
        self.assertFalse((await self.call("what_needs_me"))["items"])
        self.emit(age=2)
        self.alerts.check()
        self.assertEqual(self.send.call_count, 2)

    async def test_policy_retry_and_standalone_hook(self):
        self.hub.adapter = "herdr"
        self.start(False)
        event = {
            "cwd": str(self.root),
            "session_id": self.uid,
            "hook_event_name": "PermissionRequest",
            "tool_name": "Sensitive",
            "tool_input": "Sensitive",
        }
        hooks.record("claude", event)
        self.alerts.check()
        self.send.assert_not_called()
        self.assertIn("policy off", self.log.getvalue())
        self.start()
        self.send.side_effect = OSError("Sensitive")
        self.alerts.check()
        self.alerts.check()
        self.send.assert_called_once()
        self.assertIn("failed", self.log.getvalue())
        with database() as db:
            db.execute("UPDATE permissions SET attempted=0")
        self.send.side_effect = None
        self.alerts.check()
        self.assertEqual(self.send.call_count, 2)
        self.assertNotIn("Sensitive", str(self.send.call_args) + self.log.getvalue())
        hooks.record("claude", event | {"hook_event_name": "PostToolUse"})
        self.assertFalse((await self.call("what_needs_me"))["items"])

    async def test_private_remote_control_route_never_proxies_or_duplicates_approval(self):
        url = "https://claude.ai/code/session_example"
        cfg = Path.home() / ".config/agent-remote-mcp/attention.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(f'[remote_control."{self.s.id}"]\nurl = "{url}"\nnative_push = true\n')
        cfg.chmod(0o600)
        self.start()
        self.emit()
        self.alerts.check()
        self.send.assert_not_called()
        (item,) = (await self.call("what_needs_me"))["items"]
        self.assertEqual(item["remote_control_url"], url)
        self.assertEqual(item["notification"], "native_push")
        self.assertNotIn(url, self.log.getvalue())
        cfg.write_text(cfg.read_text().replace("claude.ai", "example.org"))
        with self.assertRaises(ValueError):
            self.start()

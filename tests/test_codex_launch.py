import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from mcp.server.fastmcp.exceptions import ToolError

from agent_remote_mcp import cmux, codex
from agent_remote_mcp.backend import Startup, timestamp
from agent_remote_mcp.decisions import database
from agent_remote_mcp.missions import Missions
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions


class CodexLaunchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(home), CODEX_HOME=str(home / ".codex")))
        self.root = home / "sample"
        self.root.mkdir()
        self.workspace, self.surface, self.uid = (str(uuid4()) for _ in range(3))
        marker = cmux.workspace_marker(self.workspace)
        assert marker
        marker.parent.mkdir(parents=True)
        marker.touch(mode=0o600)
        self.created = time.time() - 150
        self.path = self.log()
        self.process = {
            "id": self.surface.lower(),
            "type": "terminal",
            "tty": None,
            "cmux_process_pids": [42, 43],
            "top_level_pids": [42],
        }
        self.tree = {
            "windows": [
                {
                    "workspaces": [
                        {
                            "id": self.workspace.upper(),
                            "title": "Test",
                            "panes": [{"surfaces": [self.process]}],
                        }
                    ]
                }
            ]
        }
        self.cli = self.enterContext(patch.object(cmux, "cmux", side_effect=self.response))
        self.files = self.enterContext(
            patch.object(codex, "run", return_value=f"p42\nn{self.path}\n")
        )
        self.fg = self.enterContext(patch.object(cmux, "foreground", return_value=True))
        self.enterContext(patch("agent_remote_mcp.sessions.claude_sessions", return_value=[]))
        self.info = {
            "terminal": True,
            "agent": True,
            "surface_id": self.surface,
            "workspace_id": self.workspace.upper(),
            "lifecycle": "running",
            "state": "empty",
        }
        self.enterContext(patch.object(cmux, "rpc", return_value=self.info))
        self.hub = Sessions({"sample": self.root}, "cmux")
        self.addCleanup(self.hub.direct.close)
        self.tracker = Missions(self.hub)
        self.server = build_server(self.hub, missions=self.tracker)

    def response(self, *args):
        if args[0] == "sessions":
            return {
                "sessions": [
                    {
                        "surface_id": self.surface,
                        "session_id": str(uuid4()),
                        "stored_pid_exists": True,
                        "agent": "codex",
                        "active_for_surface": False,
                        "agent_lifecycle": "idle",
                        "cwd": str(self.root),
                        "pid": 42,
                    }
                ]
            }
        return self.tree

    def log(self, **changes):
        uid = changes.get("id", self.uid)
        meta = {
            "id": uid,
            "session_id": uid,
            "timestamp": timestamp(self.created + 1),
            "source": "cli",
            "thread_source": "user",
            "cwd": str(self.root),
        } | changes
        path = codex.base_path("codex") / f"rollout-example-{uid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "session_meta", "payload": meta}) + "\n")
        self.event(path, "task_started")
        return path

    def event(self, path, name):
        with path.open("a") as f:
            print(json.dumps({"type": "event_msg", "payload": {"type": name}}), file=f)

    def pending(self):
        def partial(project, agent, task, *, bind, **kwargs):
            bind(self.surface.upper(), self.workspace)
            return Startup("tab", True, None, "unconfirmed").summary(agent, project)

        with patch.object(self.hub, "spawn", side_effect=partial):
            result = self.tracker.spawn("sample", "codex", "Task", False, None, None)
        start = result["launch_id"]
        with database() as db:
            db.execute(
                "UPDATE launches SET created=?,status='failed' WHERE id=?", (self.created, start)
            )
            db.execute(
                "INSERT INTO participants VALUES (?,?,?,?,?)",
                (start, "codex/" + self.uid, time.time(), "working", 0),
            )
        return start

    async def test_late_confirmation_keeps_receipt_and_uses_real_id(self):
        start = self.pending()
        with patch.object(self.hub, "spawn") as launch:
            (agent,) = self.tracker.listing(start)["missions"][0]["agents"]
            self.assertEqual(agent["registration"], "confirmed")
            self.assertEqual(agent["task_status"], "submitted")
            self.assertEqual(agent["session_id"], "codex/" + self.uid)
            self.assertEqual(agent["state"], "working")
            launch.assert_not_called()
        self.event(self.path, "task_complete")
        result = await self.server.call_tool("read_session", {"session_id": start})
        assert isinstance(result, tuple) and isinstance(result[1], dict)
        self.assertEqual(result[1]["state"], "idle")
        self.assertEqual(result[1]["id"], agent["session_id"])
        self.assertTrue(result[1]["can_send"])
        with patch.object(
            cmux,
            "message",
            return_value={"session_id": agent["session_id"], "delivery": "delivered"},
        ) as send:
            await self.server.call_tool("send_message", {"session_id": start, "text": "Continue"})
            self.assertEqual(send.call_args.args[0].uid, self.uid)
        self.process.update(top_level_pids=[43])
        self.files.return_value = f"p43\nn{self.path}\n"
        with self.assertRaises(ToolError):
            await self.server.call_tool("read_session", {"session_id": start})

    def test_only_main_cli_owns_the_terminal(self):
        helper = self.log(id=str(uuid4()), source="exec")
        child = self.log(id=str(uuid4()), session_id=self.uid, thread_source="subagent")
        self.files.return_value = f"p42\nn{helper}\nn{child}\nn{self.path}\n"
        (session,) = cmux.discover()
        self.assertEqual(session.uid, self.uid)
        self.assertEqual(session.state, "working")
        self.event(self.path, "task_complete")
        self.assertEqual(cmux.discover()[0].state, "idle")
        self.event(self.path, "task_started")
        self.assertEqual(cmux.discover()[0].state, "working")
        self.info.update(waiting_on_human=True)
        self.assertEqual(self.hub.read(session.id, 1, False, None)["state"], "needs_input")
        self.files.return_value = f"p42\nn{helper}\nn{child}\n"
        self.assertFalse(cmux.discover())

    def test_no_binding_on_ambiguous_moved_or_stale_process(self):
        start = self.pending()
        second = self.log(id=str(uuid4()))
        self.files.return_value = f"p42\nn{self.path}\nn{second}\n"
        self.assertFalse(cmux.discover())
        self.files.return_value = f"p42\nn{self.path}\n"
        self.fg.return_value = False
        self.assertFalse(cmux.discover())
        self.fg.return_value = True
        self.log(timestamp=timestamp())
        self.assertEqual(
            self.tracker.listing(start)["missions"][0]["agents"][0]["registration"], "failed"
        )
        self.process.update(cmux_process_pids=[43])
        self.assertFalse(cmux.discover())
        self.assertRaises(ValueError, self.tracker.launch_session, start)

    def test_no_log_discovery_outside_provider_or_from_unstarted_log(self):
        external = self.root / self.path.name
        external.write_bytes(self.path.read_bytes())
        self.assertIsNone(codex.interactive_log(external, 42))
        self.path.write_text(self.path.read_text().splitlines()[0] + "\n")
        self.assertFalse(cmux.discover())

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from websockets.sync.server import unix_serve

from agent_remote_mcp import codex, steer
from agent_remote_mcp.decisions import Decisions
from agent_remote_mcp.sessions import Sessions


class AppServerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(
            patch.dict(os.environ, {"CODEX_HOME": str(self.root), "HOME": str(self.root)})
        )
        self.enterContext(patch("agent_remote_mcp.sessions.claude_sessions", return_value=[]))
        self.uid = str(uuid4())
        self.thread = {
            "id": self.uid,
            "name": "sample",
            "cwd": str(self.root),
            "status": {"type": "active", "activeFlags": []},
            "updatedAt": 12345,
        }
        self.turn = {
            "id": "turn-1",
            "status": "inProgress",
            "items": [
                {"type": "agentMessage", "text": "hello"},
                {"type": "commandExecution", "text": "private"},
            ],
        }
        self.requests = []
        path = codex.socket_path()
        path.parent.mkdir()
        server = self.enterContext(unix_serve(self.handle, path=path))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.hub = Sessions({self.root.name: self.root})

    def handle(self, connection):
        for data in connection:
            method = json.loads(data)
            self.requests.append(method)
            if "id" not in method:
                continue
            results = {
                "initialize": {},
                "thread/loaded/list": {"data": [self.uid], "nextCursor": None},
                "thread/read": {"thread": self.thread},
                "thread/turns/list": {"data": [self.turn]},
                "turn/interrupt": {},
                "turn/steer": {"turnId": "turn-1"},
            }
            connection.send(json.dumps({"method": "notification", "params": {}}))
            connection.send(json.dumps({"id": method["id"], "result": results[method["method"]]}))

    def test_steer_pins_the_in_progress_turn_and_never_queues(self):
        inbox = Decisions(self.hub, None)
        sid = "codex/" + self.uid
        with patch("agent_remote_mcp.codex.run") as cli:
            receipt = steer.send(inbox, sid, "Check the other file")
            self.assertEqual(
                receipt, {"session_id": sid, "delivery": "accepted", "turn_id": "turn-1"}
            )
            self.assertEqual(self.requests[-1]["method"], "turn/steer")
            self.assertEqual(
                self.requests[-1]["params"],
                {
                    "threadId": self.uid,
                    "expectedTurnId": "turn-1",
                    "input": [{"type": "text", "text": "Check the other file"}],
                },
            )
            self.turn["id"] = "new-turn"
            self.assertEqual(steer.send(inbox, sid, "Check again")["delivery"], "unknown")
            self.turn["status"] = "completed"
            with self.assertRaises(ValueError):
                steer.send(inbox, sid, "Too late")
            self.thread["status"] = {"type": "active", "activeFlags": ["waitingOnApproval"]}
            with self.assertRaises(ValueError):
                steer.send(inbox, sid, "yes")
            self.assertEqual(sum(r["method"] == "turn/steer" for r in self.requests), 2)
            cli.assert_not_called()

    def test_native_list_preview_queue_and_interrupt(self):
        rows, warnings = self.hub.list_sessions(True)
        self.assertEqual(warnings, [])
        self.assertEqual(len(rows), 1)
        sid = rows[0]["id"]
        self.assertEqual(sid, "codex/" + self.uid)
        self.assertEqual(rows[0]["latest"]["text"], "hello")
        self.assertTrue(rows[0]["can_interrupt"])
        self.assertEqual(len(self.hub.read(sid, 3, False, None)["replies"]), 1)
        with patch("agent_remote_mcp.codex.run") as cli:
            self.hub.send(sid, "--safe")
            cli.assert_called_once_with(
                "codex",
                "queue",
                "--remote",
                f"unix://{codex.socket_path()}",
                "--thread",
                self.uid,
                "--message=--safe",
                cwd=self.root,
            )
        self.hub.interrupt(sid)
        self.assertEqual(self.requests[-1]["method"], "turn/interrupt")
        self.assertEqual(self.requests[-1]["params"], {"threadId": self.uid, "turnId": "turn-1"})
        self.assertNotIn("thread/resume", [event["method"] for event in self.requests])

    def test_approval_unloaded_threads_subagents_and_outside_scope(self):
        sid = "codex/" + self.uid
        self.thread["status"] = {"type": "active", "activeFlags": ["waitingOnApproval"]}
        row = self.hub.read(sid, 1, False, None)
        self.assertEqual(row["state"], "needs_input")
        self.assertFalse(row["can_send"] or row["can_interrupt"])
        with self.assertRaises(ValueError):
            self.hub.interrupt(sid)
        for change in [
            {"parentThreadId": str(uuid4())},
            {"status": {"type": "notLoaded"}},
            {"cwd": str(self.root.parent)},
            {"id": str(uuid4())},
        ]:
            with patch.dict(self.thread, change):
                self.assertEqual(self.hub.list_sessions(False)[0], [])
                with self.assertRaises(ValueError):
                    self.hub.send(sid, "do not send")

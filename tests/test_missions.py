import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agent_remote_mcp import hooks
from agent_remote_mcp.backend import Live, Startup, Terminal, timestamp
from agent_remote_mcp.decisions import database
from agent_remote_mcp.missions import Missions
from agent_remote_mcp.projects import checkout
from agent_remote_mcp.sessions import Sessions


class MissionTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.root = self.home / "sample"
        self.root.mkdir()
        self.hub = Sessions({"sample": self.root}, "cmux")
        self.live = {}
        self.enterContext(patch.object(self.hub, "external", return_value=(self.live, [])))
        self.tracker = Missions(self.hub)
        self.surf = str(uuid4())
        self.ws = str(uuid4())
        self.s = Live(
            "codex",
            str(uuid4()),
            self.root,
            "task",
            "working",
            pid=123,
            terminal=Terminal("cmux", self.surf, "tab", True, workspace_id=self.ws),
        )
        self.addCleanup(self.hub.direct.close)

    def partial(self, project, agent, task, *, bind, **placement):
        bind(self.surf, self.ws if self.hub.adapter == "cmux" else "term_example")
        return Startup("tab", True, None, "unconfirmed").summary(agent, project)

    def test_late_registration_and_retry_after_restart(self):
        with patch.object(self.hub, "spawn", side_effect=self.partial) as spawn:
            key = uuid4().hex[:24]
            r = self.tracker.spawn("sample", "codex", "Sensitive", False, None, key)
            self.assertEqual(r["launch_id"], r["start_id"])
            self.assertEqual(r["registration"], "registering")
            tracker = Missions(self.hub)
            with self.assertRaisesRegex(ValueError, "Never resubmit"):
                tracker.spawn("sample", "codex", "Sensitive", False, None, key)
            spawn.assert_called_once()
            self.live[self.s.id] = (self.s, self.root)
            (agent,) = tracker.listing(r["mission_id"])["missions"][0]["agents"]
            self.assertEqual((agent["session_id"], agent["registration"]), (self.s.id, "confirmed"))
            self.assertNotIn("Sensitive", str(agent))
            self.hub.roots.clear()
            self.assertFalse(tracker.listing(None)["missions"])

    def test_mismatch_or_timeout_never_relaunches(self):
        with patch.object(self.hub, "spawn", side_effect=self.partial) as spawn:
            r = self.tracker.spawn("sample", "codex", "Task", False, None, None)
            with database() as db:
                db.execute("UPDATE launches SET anchor=?, created=created-100", (str(uuid4()),))
            self.live[self.s.id] = (self.s, self.root)
            (agent,) = self.tracker.listing(r["mission_id"])["missions"][0]["agents"]
            self.assertEqual(agent["registration"], "failed")
            self.assertIsNone(agent["session_id"])
            spawn.assert_called_once()

    def test_worktree_and_shared_terminal_are_observations_only(self):
        linked = self.home / "linked"
        linked.mkdir()
        admin = self.root / ".git/worktrees/linked"
        admin.mkdir(parents=True)
        (linked / ".git").write_text(f"gitdir: {admin}")
        (admin / "commondir").write_text("../..")
        (admin / "gitdir").write_text(str(self.root))
        self.assertFalse(checkout(self.root, linked))
        (admin / "gitdir").write_text(str(linked / ".git"))
        self.assertTrue(checkout(self.root, linked))
        with patch.object(self.hub, "spawn", side_effect=self.partial):
            r = self.tracker.spawn("sample", "codex", "Task", False, None, None)
        f = self.home / ".cmuxterm/events.jsonl"
        f.parent.mkdir()
        with f.open("w") as out:
            for folder, workspace in (
                (linked, self.ws),
                (self.home, self.ws),
                (linked, str(uuid4())),
            ):
                key = "cmux-feed-v1:" + ":".join(
                    base64.b64encode(v.encode()).decode() for v in ("codex", str(uuid4()))
                )
                event = {
                    "name": "agent.hook.PostToolUse",
                    "surface_id": self.surf.upper(),
                    "workspace_id": workspace.upper(),
                    "occurred_at": timestamp(),
                    "payload": {
                        "session_id": key,
                        "cwd": str(folder),
                        "phase": "received",
                        "hook_event_name": "PostToolUse",
                    },
                }
                print(json.dumps(event), file=out)
        first, child = self.tracker.listing(None)["missions"][0]["agents"]
        self.assertTrue(child["worktree"] and child["observation_only"])
        self.assertEqual(child["parent_start"], r["start_id"])
        self.assertEqual(first["registration"], "registering")
        self.assertEqual(len(Missions(self.hub).listing(None)["missions"][0]["agents"]), 2)

    def test_herdr_terminal_and_pane_and_explicit_helper(self):
        self.hub.adapter = "herdr"
        with patch.object(self.hub, "spawn", side_effect=self.partial):
            r = self.tracker.spawn("sample", "codex", "Task", False, None, None)
        agent = Live(
            "codex",
            str(uuid4()),
            self.root,
            "task",
            "working",
            terminal=Terminal("herdr", self.surf, "ws", True, terminal_id="term_example"),
        )
        self.live[agent.id] = (agent, self.root)
        with patch.dict(os.environ, HERDR_PANE_ID=self.surf):
            hooks.record(
                "codex",
                {"session_id": str(uuid4()), "cwd": str(self.root), "hook_event_name": "Stop"},
            )
        lead, child = self.tracker.listing(None)["missions"][0]["agents"]
        self.assertEqual(lead["session_id"], agent.id)
        self.assertTrue(child["observation_only"])
        with patch.object(self.hub, "spawn", return_value={"id": "job", "state": "working"}):
            new = self.tracker.spawn("sample", "claude", "Task", False, r["mission_id"], None)
        self.assertEqual(new["mission_id"], r["mission_id"])
        self.assertNotEqual(new["start_id"], r["start_id"])

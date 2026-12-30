import os
import signal
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from agent_remote_mcp import cmux, herdr
from agent_remote_mcp.backend import Live, Terminal, timestamp
from agent_remote_mcp.decisions import Decisions, database
from agent_remote_mcp.direct import Job
from agent_remote_mcp.missions import Missions
from agent_remote_mcp.sessions import Sessions


class Deadlines(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(home)))
        self.root = home / "sample"
        self.root.mkdir()
        self.hub = Sessions({"sample": self.root}, "cmux")
        self.live = {}
        self.enterContext(patch.object(self.hub, "external", return_value=(self.live, [])))
        self.alerts = Mock()
        self.alerts.config.notify_on_attention = True
        self.alerts.broadcast.return_value = True
        self.inbox = Decisions(self.hub, self.alerts)
        self.tracker = self.restart()
        self.due = timestamp(time.time() + 30)
        self.surface, self.anchor = str(uuid4()), str(uuid4())
        self.send = self.enterContext(patch.object(cmux, "run"))
        self.enterContext(patch.object(cmux, "foreground_pid", return_value=15))
        self.info = {
            "agent": True,
            "lifecycle": "running",
            "state": "empty",
            "workspace_id": self.anchor.upper(),
        }
        self.enterContext(patch.object(cmux, "input_state", return_value=self.info))
        self.fake = self.enterContext(patch.object(self.hub, "spawn", side_effect=self.start))

    def restart(self):
        worker = Missions(self.hub)
        worker.inbox = self.inbox
        return worker

    def start(self, project, agent, task, *, bind, **placement):
        bind(self.surface, self.anchor)
        assert self.hub.adapter is not None
        term = Terminal(
            self.hub.adapter,
            self.surface,
            "test",
            True,
            workspace_id=self.anchor,
            terminal_id=self.anchor,
        )
        uid = str(uuid4())
        self.agent = Live("codex", uid, self.root, self.anchor, "working", pid=15, terminal=term)
        self.live[self.agent.id] = self.agent, self.root
        return {"state": "working", "id": self.agent.id, "_pid": 15}

    def launch(self):
        return self.tracker.spawn("sample", "codex", "Private task", False, None, None, self.due)

    def expire(self, seconds=1):
        with database() as db:
            db.execute("UPDATE deadlines SET due=?", (time.time() - seconds,))

    def finish(self):
        with database() as db:
            db.execute("UPDATE deadlines SET claimed=claimed-61")
        worker = self.restart()
        worker.check_deadlines()
        worker.check_deadlines()
        return worker.listing(None)["missions"][0]["deadline_check"]

    def test_only_explicit_at_creation(self):
        for deadline in ("", "2030-04-10T12:30", timestamp(100), timestamp(time.time() + 864000)):
            with self.assertRaises(ValueError):
                self.tracker.spawn("sample", "codex", "Task", False, None, None, deadline)
        self.fake.assert_not_called()
        mid = self.tracker.spawn("sample", "codex", "Task", False, None, None)["mission_id"]
        with self.assertRaises(ValueError):
            self.tracker.reserve("sample", "agy", mid, None, self.due)
        self.tracker.check_deadlines()
        self.assertNotIn("deadline", self.tracker.listing(None)["missions"][0])
        self.send.assert_not_called()
        mid = self.launch()["mission_id"]
        _, _, due = self.tracker.reserve("sample", "agy", mid, None)
        self.assertEqual(timestamp(due), self.due)
        self.expire()
        with self.assertRaises(ValueError):
            self.tracker.reserve("sample", "agy", mid, None)

    def test_restart_no_duplicate_signal_or_alert(self):
        launch = self.launch()
        self.tracker.check_deadlines()
        self.expire()
        worker = self.restart()
        worker.listing(None)
        self.send.assert_not_called()
        worker.check_deadlines()
        self.tracker.check_deadlines()
        report = self.finish()
        self.send.assert_called_once_with("cmux", "send-key", "--surface", self.surface, "escape")
        self.assertEqual(report["interrupts"], {launch["start_id"]: "requested"})
        self.assertEqual(report["notification"], "sent")
        self.alerts.broadcast.assert_called_once()
        self.assertNotIn("Private", str(self.alerts.broadcast.call_args) + str(report))
        self.assertEqual(worker.overdue()[0]["remaining"][0]["state"], "working")
        self.live[self.agent.id] = replace(self.agent, state="idle"), self.root
        self.assertFalse(worker.overdue())

    def test_unknown_result_after_crash_is_observed_only(self):
        self.launch()
        self.expire()
        with database() as db:
            db.execute("UPDATE deadlines SET claimed=due")
        self.assertEqual(self.finish()["interrupts"], {})
        self.send.assert_not_called()
        self.alerts.broadcast.assert_called_once()

    def test_no_keystroke_on_changed_or_uncertain_target(self):
        self.launch()
        row = self.tracker.rows()[0]
        for attr in ({"pid": 12}, {"state": "needs_input"}, {"terminal": None}):
            self.live[self.agent.id] = replace(self.agent, **attr), self.root
            self.assertNotEqual(self.tracker.request_interrupt(row, time.time() + 30), "requested")
        self.live[self.agent.id] = self.agent, self.root
        with patch.object(self.inbox.feed, "current", return_value={("sample", self.agent.id): {}}):
            self.assertEqual(
                self.tracker.request_interrupt(row, time.time() + 30), "permission_or_unknown"
            )
        self.info["state"] = "draft"
        self.expire()
        self.tracker.check_deadlines()
        self.assertEqual(self.finish()["interrupts"][row["id"]], "unconfirmed")
        self.send.assert_not_called()

    def test_active_helper_seen_but_never_controlled(self):
        r = self.launch()
        with database() as db:
            db.execute(
                "INSERT INTO participants VALUES(?,?,?,?,?)",
                (r["start_id"], "agy/child", time.time(), "working", 1),
            )
        self.expire()
        self.tracker.check_deadlines()
        self.assertEqual(self.finish()["interrupts"][r["start_id"]], "shared")
        self.assertEqual(len(self.tracker.overdue()[0]["remaining"]), 2)
        self.send.assert_not_called()

    def test_late_wake_report_only(self):
        r = self.launch()
        self.expire(90)
        self.tracker.check_deadlines()
        self.assertEqual(self.finish()["interrupts"][r["start_id"]], "outside_grace")
        self.send.assert_not_called()

    def test_herdr_checks_exact_conversation_and_terminal(self):
        self.hub.adapter = "herdr"
        self.launch()
        current = {
            "pane_id": self.surface,
            "name": "changed",
            "terminal_id": self.anchor,
            "agent_session_id": self.agent.uid,
            "interactive_ready": True,
            "agent_status": "working",
        }
        with (
            patch.object(herdr, "command", return_value={"agent": current}) as command,
            patch.object(herdr, "prompt_view", return_value="› "),
        ):
            self.expire()
            self.tracker.check_deadlines()
            command.assert_called_with("agent", "send-keys", self.surface, "esc")
            current["agent_session_id"] = str(uuid4())
            self.assertEqual(
                self.tracker.request_interrupt(self.tracker.rows()[0], time.time() + 30),
                "unverified",
            )

    def test_native_soft_signal_and_quiet_completion(self):
        proc = Mock(pid=64)
        proc.poll.return_value = None
        job = Job("claude", self.root, "test", process=proc)
        self.hub.direct.jobs[job.id] = job
        with patch.object(self.hub.direct, "spawn", return_value=job.summary()):
            self.tracker.spawn("sample", "claude", "task", True, None, None, self.due)
        self.expire()
        self.tracker.check_deadlines()
        proc.send_signal.assert_called_once_with(signal.SIGINT)
        proc.terminate.assert_not_called()
        proc.kill.assert_not_called()
        job.state = "idle"
        self.assertEqual(self.finish()["notification"], "all_inactive")
        self.alerts.broadcast.assert_not_called()

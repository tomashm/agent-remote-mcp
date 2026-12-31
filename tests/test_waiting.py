import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agent_remote_mcp import cmux, composer, herdr, transcripts, waiting
from agent_remote_mcp.attention import Attention
from agent_remote_mcp.backend import Live, Terminal, timestamp
from agent_remote_mcp.decisions import Decisions, database
from agent_remote_mcp.missions import Missions
from agent_remote_mcp.notifications import Command, Config, Notifications
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions

MENU = "Format?\n› 1. Text\n  2. JSON\nEnter to select · Esc to cancel"


class WaitingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(home), CODEX_HOME=str(home / "provider")))
        self.root = home / "sample"
        self.root.mkdir()
        self.hub = Sessions({"sample": self.root}, "cmux")
        self.addCleanup(self.hub.direct.close)
        self.agent = Live(
            "codex",
            str(uuid4()),
            self.root,
            "Example",
            "idle",
            pid=42,
            terminal=Terminal("cmux", "tab", "workspace", True),
        )
        self.live = {self.agent.id: (self.agent, self.root)}
        self.enterContext(patch.object(self.hub, "external", return_value=(self.live, [])))
        self.info = self.enterContext(
            patch.object(cmux, "input_state", return_value={"agent": True, "state": "empty"})
        )
        self.screen = self.enterContext(patch.object(cmux, "run", return_value="› "))
        self.process_list = self.enterContext(
            patch.object(waiting, "run", return_value="42 1 S codex")
        )
        self.send = self.enterContext(patch("agent_remote_mcp.notifications.send"))
        self.alerts = Notifications(
            self.hub,
            Config(
                notifiers=[Command(type="command", argv=["/bin/echo"], allow_manual=True)],
                notify_on_attention=True,
            ),
        )
        self.inbox = Decisions(self.hub, self.alerts)
        self.scan = Attention(self.inbox, None)

    def log(self, uid: str, *records: dict, root=None):
        folder = transcripts.base_path("codex") / datetime.now().strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-test-{uid}.jsonl"
        with path.open("a") as out:
            if not out.tell():
                print(
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {"cwd": str(root or self.root), "id": uid},
                        }
                    ),
                    file=out,
                )
            for record in records:
                print(json.dumps({"timestamp": timestamp(), **record}), file=out)
        return path

    def helper(self, state="working", age=20):
        uid = str(uuid4())
        with database() as db:
            db.execute(
                "INSERT INTO launches(id,mission,root,agent,created,status,session) VALUES('launch','mission',?,'codex',?,'confirmed',?)",
                (str(self.root), time.time() - 600, self.agent.id),
            )
            db.execute(
                "INSERT INTO participants VALUES('launch',?,?,?,0)",
                ("codex/" + uid, time.time() - age, state),
            )
        return uid

    async def test_roster_paged_no_notification_service(self):
        other = replace(self.agent, uid=str(uuid4()), state="working", terminal=None)
        self.live[other.id] = other, self.root
        self.screen.return_value = MENU
        tracker = Missions(self.hub)
        server = build_server(self.hub, missions=tracker)
        self.assertIsNotNone(tracker.poll_attention)
        assert tracker.poll_attention
        self.assertEqual(tracker.poll_attention()["session_count"], 2)
        first = await server.call_tool("what_needs_me", {"limit": 1})
        assert isinstance(first, tuple)
        page = first[1]
        assert isinstance(page, dict)
        self.assertEqual(page["session_counts"], {"working": 1, "waiting_for_user": 1})
        self.assertEqual(page["sessions"][0]["session_id"], self.agent.id)
        self.assertEqual(page["items"][0]["question"], "Format?")
        next_page = await server.call_tool("what_needs_me", {"offset": 1})
        assert isinstance(next_page, tuple)
        assert isinstance(next_page[1], dict)
        self.assertEqual(next_page[1]["sessions"][0]["state"], "working")
        self.assertFalse(next_page[1]["items"])
        self.send.assert_not_called()

    def test_age_survives_restart_and_reminder_resets_on_change_or_clear(self):
        self.screen.return_value = MENU
        start = time.time()
        with patch("time.time", return_value=start) as clock:
            self.scan.check(set())
            clock.return_value += 59
            self.scan.check(set())
            self.send.assert_not_called()
            clock.return_value += 1
            self.scan.check(set())
            self.send.assert_called_once()
            scan = Attention(self.inbox, None)
            scan.check(set())
            scan.check(set())
            self.send.assert_called_once()
            self.assertEqual(scan.snapshot()["items"][0]["age_seconds"], 60)
            self.screen.return_value = MENU.replace("Format?", "Output?")
            self.assertEqual(scan.snapshot()["items"][0]["age_seconds"], 0)
            self.screen.return_value = "Use Touch ID to continue\n› "
            self.assertFalse(scan.snapshot()["items"])
            self.screen.return_value = MENU
            scan.check(set())
            clock.return_value += 61
            scan.check(set())
            self.assertEqual(self.send.call_count, 2)
            self.assertNotIn("Format?", str(self.send.call_args_list))

    def test_helper_touch_id_uses_exact_log_never_parent_terminal(self):
        uid = self.helper()
        path = self.log(
            uid,
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "output": "Process running with session ID 1\nsensitive\nWaiting for Touch ID...",
                },
            },
        )
        with patch.object(
            waiting.Processes, "open_logs", return_value={"codex/" + uid: (path, 42)}
        ):
            page = self.scan.snapshot()
            (item,) = page["items"]
            self.assertEqual(item["session_id"], "codex/" + uid)
            self.assertTrue(item["observation_only"] and item["needs_local_presence"])
            self.assertEqual(item["waiting_for"], "Touch ID")
            self.assertNotIn("sensitive", json.dumps(page))
            self.assertTrue(all(call.args[-1] == "tab" for call in self.screen.call_args_list))
            self.log(uid, {"type": "event_msg", "payload": {"type": "task_complete"}})
            result = self.scan.snapshot()
            self.assertEqual(result["session_counts"], {"finished": 2})
            self.assertFalse(result["items"])

    def test_observer_without_recent_evidence_is_not_working_forever(self):
        self.helper("working", age=400)
        page = self.scan.snapshot()
        self.assertEqual(page["sessions"][0]["reason"], "helper activity unconfirmed")
        self.assertFalse(page["items"])

    def test_current_terminal_auth_and_herdr_placeholder(self):
        self.live[self.agent.id] = (
            replace(self.agent, terminal=Terminal("herdr", "pane", "tab", True)),
            self.root,
        )
        with (
            patch.object(herdr, "screen", return_value="Please use Touch ID") as screen,
            patch.object(herdr, "prompt_view", return_value="› Ask Codex to do anything") as prompt,
        ):
            self.assertEqual(self.scan.snapshot()["items"][0]["waiting_for"], "Touch ID")
            screen.return_value = "Waiting for Touch ID\n› Ask Codex to do anything"
            self.assertFalse(self.scan.snapshot()["items"])
            prompt.return_value = "› private draft"
            self.assertTrue(waiting.draft(self.live[self.agent.id][0]))
            page = self.scan.snapshot()
            self.assertFalse(page["items"])
            self.assertNotIn("private draft", json.dumps(page))

    def test_draft_hidden_and_faint_placeholder_ignored(self):
        self.info.return_value = {
            "agent": True,
            "workspace_id": "workspace",
            "state": "draft",
            "blocks_typing": True,
        }
        with patch.object(composer, "read", return_value="") as read:
            self.assertFalse(waiting.draft(self.agent))
            read.return_value = "unsent text"
            self.assertTrue(waiting.draft(self.agent))
            page = self.scan.snapshot()
            self.assertFalse(page["items"])
            self.assertNotIn("unsent text", json.dumps(page))
            read.return_value = None
            self.assertFalse(waiting.draft(self.agent))

    def switch(self, agent, state="idle"):
        session = replace(
            self.agent, agent=agent, state=state, updated=timestamp(time.time() - 3600)
        )
        self.live.clear()
        self.live[session.id] = session, self.root
        return session

    def test_idle_composer_does_not_request_attention_or_send_push(self):
        self.switch("claude")
        self.info.return_value = {"agent": True, "state": "draft", "blocks_typing": True}
        for text in (cmux.NUDGE, "unsent text"):
            with (
                self.subTest(text=text),
                patch.object(waiting, "run", return_value=f"────\n❯ {text}\n────"),
                patch("time.time", return_value=time.time()) as clock,
            ):
                self.scan.check(set())
                clock.return_value += 90
                self.scan.check(set())
                page = self.scan.snapshot()
                self.assertEqual(page["session_counts"], {"finished": 1})
                self.assertFalse(page["items"])
                self.send.assert_not_called()
                self.assertNotIn(text, json.dumps(page))

    def test_only_a_blocked_delivery_requires_draft_review(self):
        session = self.switch("claude")
        self.info.return_value = {"agent": True, "state": "draft", "blocks_typing": True}
        queued = {
            "kind": "message",
            "status": "queued",
            "project": "sample",
            "id": "delivery",
            "session_id": session.id,
            "created_at": timestamp(),
            "age_seconds": 1,
            "waiting_for": "blocked prompt",
        }
        with (
            patch.object(self.scan, "outstanding", return_value=[queued.copy()]) as followups,
            patch.object(waiting, "run", return_value="────\n❯ unsent text\n────") as view,
        ):
            page = self.scan.snapshot()
            (item,) = page["items"]
            self.assertEqual(item["blocked_by"], "draft")
            self.assertTrue(item["needs_local_presence"])
            self.assertEqual(page["sessions"][0]["reason"], "draft")
            self.assertNotIn("unsent text", json.dumps(page))
            followups.return_value = [queued.copy()]
            view.return_value = f"────\n❯ {cmux.NUDGE}\n────"
            page = self.scan.snapshot()
            self.assertNotIn("blocked_by", page["items"][0])
            self.assertEqual(page["session_counts"], {"finished": 1})
            followups.return_value = []
            view.return_value = "────\n❯ unsent text\n────"
            self.assertFalse(self.scan.snapshot()["items"])

    def test_local_commands_and_injected_context_do_not_start_claude_turns(self):
        self.switch("claude")
        now = time.time()
        end = {
            "type": "assistant",
            "message": {"stop_reason": "end_turn"},
            "timestamp": timestamp(now - 4000),
        }
        for extra in (
            {"isMeta": True},
            {"message": {"content": "<command-name>/help</command-name>"}},
            {"message": {"content": "<local-command-stdout>Done</local-command-stdout>"}},
        ):
            local = {
                "type": "user",
                "message": {"content": "note"},
                "timestamp": timestamp(now - 1),
                **extra,
            }
            with patch.object(waiting, "events", return_value=[local, end]):
                self.assertEqual(self.scan.snapshot()["session_counts"], {"finished": 1})

    def test_stale_transcript_cannot_revive_idle_session(self):
        self.switch("claude")
        with patch.object(
            waiting, "evidence", return_value=waiting.Evidence("working", time.time() - 1800)
        ) as evidence:
            self.assertEqual(self.scan.snapshot()["session_counts"], {"finished": 1})
            evidence.return_value = waiting.Evidence("working", time.time() - 2)
            self.assertEqual(self.scan.snapshot()["session_counts"], {"working": 1})

    def test_old_busy_flag_requires_current_evidence(self):
        self.switch("agy", "working")
        self.info.return_value = {"state": "unknown", "agent": True, "lifecycle": "unknown"}
        self.screen.return_value = "> Plan mode: example (shift+tab to cycle)"
        with patch.object(
            waiting, "evidence", return_value=waiting.Evidence("idle", time.time() - 3630)
        ):
            self.assertEqual(self.scan.snapshot()["session_counts"], {"finished": 1})
            self.screen.return_value = "Esc to interrupt\n> "
            self.assertEqual(self.scan.snapshot()["session_counts"], {"working": 1})
            self.screen.return_value = MENU
            self.assertEqual(self.scan.snapshot()["session_counts"], {"waiting_for_user": 1})
            self.screen.side_effect = ValueError("Unavailable")
            self.assertEqual(self.scan.snapshot()["session_counts"], {"blocked": 1})

    def test_process_wait_is_scoped_and_ssh_alone_is_not_touch_id(self):
        self.live[self.agent.id] = replace(self.agent, state="working"), self.root
        self.process_list.return_value = "42 1 S codex\n44 42 S ssh\n45 1 S ssh-askpass"
        self.assertFalse(self.scan.snapshot()["items"])
        self.process_list.return_value += "\n46 44 S ssh-askpass"
        self.assertEqual(self.scan.snapshot()["items"][0]["source"], "process")
        self.process_list.return_value = "42 1 T codex"
        page = self.scan.snapshot()
        self.assertFalse(page["items"])
        self.assertEqual(page["sessions"][0]["state"], "blocked")
        self.assertIn("suspended", page["sessions"][0]["reason"])

    def test_decision_once_then_answer_is_a_receipt_not_a_user_wait(self):
        ticket = self.inbox.request(self.agent.id, "Which?", [], None, False, None)
        self.send.reset_mock()
        with database() as db:
            db.execute("UPDATE decisions SET created=created-70")
        self.scan.check(set())
        self.scan.check(set())
        self.send.assert_called_once()
        self.assertGreaterEqual(self.scan.snapshot()["sessions"][0]["age_seconds"], 70)
        self.inbox.answer(ticket["id"], "Text")
        page = self.scan.snapshot()
        self.assertFalse(page["items"])
        self.assertEqual(page["session_counts"], {"finished": 1})

    def test_permission_reminder_requires_an_open_permission_and_respects_native_push(self):
        now = time.time()
        with database() as db:
            db.execute(
                "INSERT INTO permissions(root,session,created,action,alert,attempted) VALUES(?,?,?,'use a tool','command_completed',?)",
                (str(self.root), self.agent.id, now - 120, now - 30),
            )
        self.scan.check(set())
        self.send.assert_not_called()
        with database() as db:
            db.execute("UPDATE permissions SET attempted=attempted-40")
        self.scan.check(set())
        self.scan.check(set())
        self.send.assert_called_once()
        self.assertIn("Permission still pending", str(self.send.call_args))
        with database() as db:
            db.execute("UPDATE permissions SET alert='native_push',created=created+1")
        self.scan.check(set())
        self.send.assert_called_once()

    def test_shared_process_never_attributes_a_local_prompt_to_a_random_thread(self):
        other = replace(self.agent, uid=str(uuid4()), terminal=None)
        self.live[other.id] = other, self.root
        self.process_list.return_value = "42 1 S codex\n46 42 S ssh-askpass"
        self.assertFalse(self.scan.snapshot()["items"])

    def test_codex_completion_reconciles_permission_only_in_own_project(self):
        when = time.time() - 40
        with database() as db:
            db.execute(
                "INSERT INTO permissions(root,session,created,action) VALUES(?,?,?,'use a tool')",
                (str(self.root), self.agent.id, when),
            )
        path = self.log(
            self.agent.uid,
            {"type": "event_msg", "payload": {"type": "task_complete"}},
            root=self.root.parent,
        )
        self.assertEqual(self.scan.snapshot()["items"][0]["kind"], "permission")
        path.unlink()
        self.log(self.agent.uid, {"type": "event_msg", "payload": {"type": "task_complete"}})
        self.assertFalse(self.scan.snapshot()["items"])

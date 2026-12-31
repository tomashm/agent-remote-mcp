import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError
from test_direct import install_stubs

from agent_remote_mcp import cmux, herdr
from agent_remote_mcp.backend import DeliveryUnconfirmed, Live, Startup, Terminal
from agent_remote_mcp.chief import Chief, Settings
from agent_remote_mcp.decisions import Decisions, database
from agent_remote_mcp.notifications import Command, Config, Notifications
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions

MENU = "Private screen\n❯ 1. Text\n  2. JSON\nEnter to select · Esc to cancel"
CLI = "agent-remote decide --port 8377 --allow-control"


class AttentionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "CMUX_SURFACE_ID": "source"}))
        self.root = home / "example"
        self.root.mkdir()
        self.config = home / ".config/agent-remote-mcp"
        self.config.mkdir(parents=True)
        self.hub = Sessions({self.root.name: self.root}, "cmux")
        self.addCleanup(self.hub.direct.close)
        self.enterContext(patch.dict(os.environ, PATH=str(home / "bin")))
        self.agent = Live(
            "codex",
            "thread",
            self.root,
            "Example",
            "idle",
            pid=12,
            terminal=Terminal("cmux", "surface", "work", True),
        )
        self.sid = self.agent.id
        self.live = {self.sid: (self.agent, self.root)}
        self.external = self.enterContext(
            patch.object(self.hub, "external", return_value=(self.live, []))
        )
        self.enterContext(
            patch.object(cmux, "input_state", return_value={"agent": True, "state": "empty"})
        )
        self.screen = self.enterContext(patch.object(cmux, "run", return_value="› "))
        self.ticket = "a1234567-1000-4000-8000-000000000000"
        self.sent = self.enterContext(
            patch.object(
                cmux,
                "message",
                return_value={
                    "delivery": "queued",
                    "message_id": self.ticket[:8],
                    "session_id": self.sid,
                    "_original": self.ticket,
                },
            )
        )
        self.original = {
            "id": self.ticket,
            "state": "queued",
            "sender_surface_id": "source",
            "recipient_surface_id": "surface",
        }
        self.mail = self.enterContext(patch.object(cmux, "inbox", return_value=[self.original]))
        self.server = build_server(self.hub, decision_cli=CLI)

    async def call(self, name, **args):
        result = await self.server.call_tool(name, args)
        assert isinstance(result, tuple)
        return result[1]

    def enable_alerts(self):
        command = Command(type="command", argv=["/bin/echo"], allow_manual=True)
        config = Config(notifiers=[command], notify_on_attention=True, attention_delay_seconds=0)
        alerts = Notifications(self.hub, config)
        self.server = build_server(self.hub, notifications=alerts, decision_cli=CLI)
        return alerts

    def coordinator(self, alerts=None, **settings):
        chief = Chief(Settings(enabled=True, proactive=True, **settings))
        self.server = build_server(self.hub, chief=chief, decision_cli=CLI, notifications=alerts)
        self.enterContext(patch.object(chief, "mode", return_value="active"))
        self.enterContext(patch.object(cmux, "foreground", return_value=True))
        return chief

    def overdue_answer(self, local=False):
        inbox = Decisions(self.hub, None)
        ticket = inbox.request(self.sid, "Which output?", [], None, local, None)
        inbox.answer(ticket["id"], "Private answer")
        with database() as db:
            db.execute("UPDATE decisions SET answered=answered-70 WHERE id=?", (ticket["id"],))
        return ticket

    async def test_chief_reminds_once_across_servers_then_escalates_missing_receipt(self):
        alerts = self.enable_alerts()
        chief = self.coordinator(alerts)
        ticket = self.overdue_answer()
        self.sent.return_value = {"delivery": "read", "session_id": self.sid}
        with patch.object(alerts, "notify_user") as notify:
            self.assertEqual((await self.call("what_needs_me"))["count"], 1)
            self.sent.assert_not_called()
            chief.attention.check(set())
            other = self.coordinator(alerts)
            self.live[self.sid] = (replace(self.agent, state="working"), self.root)
            other.attention.check(set())
            notify.assert_not_called()
            self.live[self.sid] = (self.agent, self.root)
            with database() as db:
                db.execute("UPDATE attention_alerts SET sent=sent-61")
            other.attention.check(set())
            chief.attention.check(set())
            notify.assert_called_once()
        self.sent.assert_called_once()
        target, text = self.sent.call_args.args
        self.assertEqual(target, self.agent)
        self.assertTrue(self.sent.call_args.kwargs["idle_only"])
        self.assertIn(f"{CLI} --resume {ticket['id']} --session-id {self.sid}", text)
        self.assertNotIn(ticket["token"], text)
        self.assertNotIn("Private answer", text)
        chief.claim()
        voice = (await self.call("what_needs_me"))["chief_today"]
        self.assertEqual(voice["counts"]["follow_up"], 1)
        (action,) = voice["follow_ups"]
        self.assertEqual(action["session_id"], self.sid)
        self.assertIn("idle", action["reason"])
        self.assertIn("pickup", action["action"])
        self.assertNotIn(ticket["token"], json.dumps(await self.call("chief_log")))

    async def test_chief_skips_unsafe_or_already_collected_answers(self):
        ticket = self.overdue_answer()
        self.overdue_answer(local=True)
        self.coordinator(private_projects=("example",)).attention.snapshot(set())
        chief = self.coordinator()
        for info in (
            {"state": "draft", "blocks_typing": True},
            {"state": "dialog"},
            {"state": "empty", "lifecycle": "running"},
        ):
            with patch.object(cmux, "input_state", return_value={"agent": True, **info}):
                chief.attention.snapshot(set())
        with patch.object(chief.inbox, "pending", return_value={("example", self.sid)}):
            chief.attention.snapshot(set())
        chief.inbox.pickup(ticket["id"], ticket["token"], False)
        with database() as db:
            db.execute("UPDATE decisions SET delivered=delivered-70")
        chief.attention.snapshot(set())
        self.sent.assert_not_called()
        self.assertFalse([r for r in chief.claim() if r["kind"] == "chief_resume"])

    async def test_chief_rechecks_original_process_and_escalates_change(self):
        self.overdue_answer()
        alerts = self.enable_alerts()
        chief = self.coordinator(alerts)
        with (
            patch.object(
                self.hub, "resolve", return_value=(replace(self.agent, pid=34), self.root)
            ),
            patch.object(alerts, "notify_user") as notify,
        ):
            chief.attention.check(set())
            notify.assert_called_once()
        self.sent.assert_not_called()

    async def test_chief_wakes_verified_queue_even_without_notifications(self):
        await self.call("send_message", session_id=self.sid, text="Original work")
        with database() as db:
            db.execute("UPDATE followups SET created=created-20")
        chief = self.coordinator()
        with patch.object(self.hub, "retry_wake", return_value={"delivery": "read"}) as wake:
            self.original["sender_surface_id"] = "different"
            chief.attention.snapshot(set())
            self.original["sender_surface_id"] = "source"
            await self.call("what_needs_me")
            wake.assert_not_called()
            self.assertEqual(chief.attention.snapshot(set())["count"], 0)
            wake.assert_called_once_with(self.sid, self.root, "surface", self.ticket)
        self.sent.assert_called_once()
        chief.claim()
        log = await self.call("chief_log")
        self.assertEqual([r["kind"] for r in log["entries"]], ["read", "chief_wake"])

    async def test_chief_clears_only_verified_stale_attention(self):
        chief = self.coordinator()
        key = ("example", self.sid)
        chief.inbox.recent({key: "Agent input"})
        self.live[self.sid] = (replace(self.agent, state="unknown", terminal=None), self.root)
        chief.attention.snapshot(set())
        self.assertEqual(chief.inbox.recent({})[key]["kind"], "input")
        self.live[self.sid] = (self.agent, self.root)
        chief.attention.snapshot(set())
        self.assertEqual(chief.inbox.recent({})[key]["kind"], "chief_clear")
        ticket = self.overdue_answer()
        chief.inbox.pickup(ticket["id"], ticket["token"], False)
        chief.attention.snapshot(set())
        self.assertEqual(chief.inbox.recent({})[key]["kind"], "decision")
        chief.inbox.pickup(ticket["id"], ticket["token"], True)
        chief.attention.snapshot(set())
        chief.attention.snapshot(set())
        self.assertEqual(chief.inbox.recent({})[key]["kind"], "chief_clear")
        self.assertEqual(len([r for r in chief.claim() if r["kind"] == "chief_clear"]), 2)
        self.sent.assert_not_called()

    async def test_chief_needs_submission_before_clearing_launch_and_respects_deadline(self):
        chief = self.coordinator()
        with database() as db:
            db.execute(
                """INSERT INTO launches(id,mission,root,agent,created,session,status)
                VALUES('start','job',?,'codex',1,?,'confirmed')""",
                (str(self.root), self.sid),
            )
            db.execute(
                """INSERT INTO followups(id,root,created,status)
                VALUES('start',?,1,'unconfirmed')""",
                (str(self.root),),
            )
            db.execute("INSERT INTO deadlines(mission,due) VALUES('job',1)")
        (item,) = chief.attention.snapshot(set())["items"]
        self.assertEqual(item["kind"], "launch")
        with database() as db:
            db.execute("UPDATE launches SET submitted='submitted'")
        self.assertFalse(chief.attention.snapshot(set())["items"])
        self.assertEqual(len([r for r in chief.claim() if r["kind"] == "chief_clear"]), 1)
        self.overdue_answer()
        chief.attention.snapshot(set())
        self.sent.assert_not_called()

    async def test_proactive_wake_can_be_disabled_for_both_kinds_of_reminder(self):
        alerts = self.enable_alerts()
        alerts.config.auto_wake = False
        chief = self.coordinator(alerts)
        await self.call("send_message", session_id=self.sid, text="Original task")
        with database() as db:
            db.execute("UPDATE followups SET created=created-20")
        self.overdue_answer()
        with patch.object(self.hub, "retry_wake") as wake:
            self.assertEqual(chief.attention.snapshot(set())["count"], 2)
            wake.assert_not_called()
        self.sent.assert_called_once()

    async def test_notification_history_is_scoped_persistent_and_independent_of_open_items(self):
        self.enable_alerts()
        with patch("agent_remote_mcp.notifications.send") as send:
            with self.assertRaises(ToolError):
                await self.call("notify_user", session_id="missing", message="Test")
            send.assert_not_called()
            await self.call(
                "notify_user", session_id="cmux:surface", message="Review\n  the output"
            )
            send.assert_called_once()
        self.server = build_server(self.hub)
        info = (await self.call("list_sessions"))["sessions"][0]
        entry = info["last_attention"]
        self.assertEqual((entry["kind"], entry["summary"]), ("notification", "Review the output"))
        self.assertTrue(entry["at"])
        self.assertGreaterEqual(entry["seconds_ago"], 0)
        self.assertEqual(
            (await self.call("read_session", session_id=self.sid))["last_attention"]["at"],
            entry["at"],
        )
        self.server = build_server(self.hub, read_only=True)
        self.assertNotIn("Review the output", json.dumps(await self.call("list_sessions")))
        self.server = build_server(self.hub)
        self.live.clear()
        voice = await self.call("what_needs_me")
        self.assertEqual(voice["count"], 0)
        self.assertEqual(voice["recent_attention"][0]["session_id"], self.sid)
        other = self.root / "other" / self.root.name
        other.mkdir(parents=True)
        self.hub.roots[self.root.name] = other
        self.assertFalse((await self.call("what_needs_me"))["recent_attention"])

    async def test_attention_age_and_privacy_settings(self):
        history = Decisions(self.hub, None)
        key = (self.root.name, self.sid)
        with patch("agent_remote_mcp.decisions.time.time", return_value=100):
            history.recent({key: "Choice needed"})
        with patch("agent_remote_mcp.decisions.time.time", return_value=135):
            self.assertEqual(history.recent({key: "Choice needed"})[key]["seconds_ago"], 35)
            history.recent({key: None})
            self.assertEqual(history.recent({key: "New question"})[key]["seconds_ago"], 0)
        self.assertFalse(history.recent({}))

    async def test_unconfirmed_delivery_alert_keeps_its_original_time(self):
        result = await self.call("send_message", session_id=self.sid, text="Test")
        with database() as db:
            db.execute(
                "INSERT INTO attention_alerts VALUES(?,?,?)",
                (str(self.root), result["follow_up_id"], 100),
            )
        with patch("agent_remote_mcp.decisions.time.time", return_value=160):
            (entry,) = (await self.call("what_needs_me"))["recent_attention"]
        self.assertEqual((entry["kind"], entry["seconds_ago"]), ("delivery", 60))
        self.assertEqual(entry["session_id"], self.sid)

    async def test_private_summary_and_history_can_be_disabled(self):
        key = (self.root.name, self.sid)
        settings = self.config / "attention.toml"
        settings.write_text("include_summary=false")
        settings.chmod(0o600)
        history = Decisions(self.hub, None)
        history.record(*key, "notification", "Private text")
        self.assertIsNone(history.recent({})[key]["summary"])
        settings.write_text("retention_days=0")
        self.assertFalse(Decisions(self.hub, None).recent({}))
        self.assertFalse(history.recent({}))

    async def test_decision_and_completion_update_the_same_agent(self):
        service = self.enable_alerts()
        with patch("agent_remote_mcp.notifications.send"):
            await self.call(
                "request_decision", session_id=self.sid, question="Which output?", options=[]
            )
            row = (await self.call("list_sessions"))["sessions"][0]["last_attention"]
            self.assertEqual((row["kind"], row["summary"]), ("decision", "Which output?"))
            service.deliver(
                {
                    "project": "example",
                    "id": self.sid,
                    "title": "Demo",
                    "state": "idle",
                    "replies": [{"text": "Report ready"}],
                }
            )
            recent = (await self.call("what_needs_me"))["recent_attention"]
            self.assertEqual([r["summary"] for r in recent], ["Report ready"])

    async def test_voice_briefing_priority_privacy_and_partial_scan(self):
        self.screen.return_value = MENU
        self.external.return_value = self.live, ["Incomplete scan"]
        ticket = await self.call(
            "request_decision",
            session_id=self.sid,
            question="Format?",
            options=["Text", "JSON"],
            recommendation="Text",
            details="private notes",
        )
        other = replace(
            self.agent,
            uid="other",
            state="working",
            terminal=Terminal("herdr", "pane", "work", True),
        )
        self.live[other.id] = (other, self.root)
        with patch.object(herdr, "screen", return_value=MENU):
            page = await self.call("what_needs_me", limit=1)
            self.assertEqual(page["warnings"], ["Incomplete scan"])
            self.assertEqual(page["count"], 2)
            (first,) = page["items"]
            self.assertEqual(
                (first["id"], first["next"], first["recommendation"]),
                (ticket["id"], "answer_decision", "Text"),
            )
            self.assertNotIn("private", json.dumps(page).lower())
            self.assertNotIn(ticket["token"], json.dumps(page))
            (second,) = (await self.call("what_needs_me", offset=1))["items"]
            self.assertEqual(second["waiting_for"], "terminal choice")
            self.assertEqual(second["session_id"], other.id)
            self.assertNotIn("Private screen", json.dumps(second))
        self.sent.assert_not_called()

    async def test_cmux_queue_survives_restart_and_wakes_once_without_replaying(self):
        receipt = await self.call("send_message", session_id=self.sid, text="Work on the report")
        self.assertNotIn(str(self.root), json.dumps(receipt))
        self.assertNotIn(self.ticket, json.dumps(receipt))
        self.server = build_server(self.hub)
        with patch.object(cmux, "wake") as wake:
            (row,) = (await self.call("what_needs_me"))["items"]
            wake.assert_not_called()
            self.assertEqual(row["id"], receipt["follow_up_id"])
            self.assertEqual(row["next"], "wake")
            self.mail.side_effect = [[self.original]] * 3 + [[{**self.original, "state": "read"}]]
            with patch.object(cmux.time, "sleep"):
                result = await self.call("follow_up", id=row["id"], action="wake")
            wake.assert_called_once_with(self.agent, self.ticket, idle_only=True)
            self.assertEqual(result["delivery"], "read")
            self.sent.assert_called_once()
            self.assertEqual((await self.call("what_needs_me"))["count"], 0)
            with self.assertRaises(ToolError):
                await self.call("follow_up", id=row["id"], action="wake")
        self.assertNotIn(b"Work on the report", (self.config / "decisions.sqlite3").read_bytes())

    async def test_queue_does_not_trust_wrong_surface_sender_or_project(self):
        receipt = await self.call("send_message", session_id=self.sid, text="test")
        uid = receipt["follow_up_id"]
        with patch.object(cmux, "wake") as wake:
            self.mail.return_value = [
                {**self.original, "sender_surface_id": "stranger", "state": "read"}
            ]
            self.assertEqual((await self.call("what_needs_me"))["items"][0]["status"], "unknown")
            self.assertEqual(
                (await self.call("follow_up", id=uid, action="wake"))["delivery"], "unknown"
            )
            self.live[self.sid] = (
                replace(self.agent, terminal=Terminal("cmux", "other", "work", True)),
                self.root,
            )
            with self.assertRaises(ToolError):
                await self.call("follow_up", id=uid, action="wake")
            wake.assert_not_called()
        other = self.root / "other" / self.root.name
        other.mkdir(parents=True)
        self.hub.roots[self.root.name] = other
        self.live.clear()
        self.assertEqual((await self.call("what_needs_me"))["count"], 0)
        with self.assertRaises(ToolError):
            await self.call("follow_up", id=uid, action="dismiss")

    async def test_passive_receipt_and_storage_failure_do_not_retry(self):
        await self.call("send_message", session_id=self.sid, text="first")
        self.original["state"] = "delivered"
        self.assertEqual((await self.call("what_needs_me"))["items"], [])
        self.mail.return_value = []
        self.assertEqual((await self.call("what_needs_me"))["items"], [])
        with patch("agent_remote_mcp.attention.database", side_effect=sqlite3.Error("private")):
            result = await self.call("send_message", session_id=self.sid, text="second")
        self.assertIn("Verify", result["tracking_error"])
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(self.sent.call_count, 2)

    async def test_partial_launch_and_herdr_timeout_need_explicit_verification(self):
        startup = Startup("workspace", True, "sign-in", "not_submitted")
        with patch.object(cmux, "spawn", return_value=startup) as spawn:
            launch = await self.call("spawn_agent", project="example", agent="agy", task="Test")
            spawn.assert_called_once()
        agent = replace(self.agent, terminal=Terminal("herdr", "pane", "work", True))
        self.live[self.sid] = (agent, self.root)
        with (
            patch.object(herdr, "screen", return_value="› "),
            patch.object(
                herdr, "message", side_effect=DeliveryUnconfirmed("Unconfirmed")
            ) as message,
        ):
            receipt = await self.call("send_message", session_id=self.sid, text="Test")
            rows = (await self.call("what_needs_me"))["items"]
            self.assertEqual(
                [r["id"] for r in rows], [launch["follow_up_id"], receipt["follow_up_id"]]
            )
            self.assertEqual(rows[0]["waiting_for"], "sign-in")
            self.assertEqual(rows[1]["status"], "unknown")
            for row in rows:
                with self.assertRaises(ToolError):
                    await self.call("follow_up", id=row["id"], action="wake")
                self.assertTrue(
                    (await self.call("follow_up", id=row["id"], action="dismiss"))["dismissed"]
                )
            self.assertEqual((await self.call("what_needs_me"))["count"], 0)
            message.assert_called_once()

    async def test_overdue_pickup_only_reminds_original_idle_agent(self):
        inbox = Decisions(self.hub, None)
        for local in (True, False):
            ticket = inbox.request(self.sid, "Format?", [], None, local, None)
            inbox.answer(ticket["id"], "Private answer")
            with self.assertRaises(ToolError):
                await self.call("follow_up", id=ticket["id"], action="resume_decision")
            with patch("agent_remote_mcp.decisions.ACK_TIMEOUT", 0):
                if local:
                    with self.assertRaises(ToolError):
                        await self.call("follow_up", id=ticket["id"], action="resume_decision")
                    continue
                self.live[self.sid] = (replace(self.agent, state="working"), self.root)
                with self.assertRaises(ToolError):
                    await self.call("follow_up", id=ticket["id"], action="resume_decision")
                self.live[self.sid] = (self.agent, self.root)
                response = await self.call("follow_up", id=ticket["id"], action="resume_decision")
                self.assertEqual(response["delivery"], "queued")
                self.sent.assert_called_once()
                target, text = self.sent.call_args.args
                self.assertEqual(target, self.agent)
                self.assertIn(f"{CLI} --resume {ticket['id']} --session-id {self.sid}", text)
                self.assertNotIn(ticket["token"], text)
                self.assertNotIn("Private answer", text)
                self.assertNotIn("Private answer", json.dumps(await self.call("what_needs_me")))

    async def test_automatic_follow_through_is_the_default(self):
        self.enable_alerts()
        control = {
            "send_message",
            "steer_session",
            "ask_session",
            "spawn_agent",
            "ask_helper",
            "follow_up",
            "wait_for_events",
            "notify_when_done",
        }
        for server, tools in (
            (self.server, control),
            (build_server(self.hub, read_only=True), set()),
        ):
            descriptions = {t.name: t.description for t in await server.list_tools()}
            guidance = {"instructions": server.instructions}
            for name in tools | {"read_session", "wait_for_session"}:
                guidance[name] = descriptions[name]
            for source, text in guidance.items():
                with self.subTest(source=source):
                    assert text is not None
                    self.assertIn("When you expect a reply, follow up automatically", text)
                    self.assertIn(
                        "wait_for_session or your own wait function, then call read_session", text
                    )
                    self.assertIn("Never ask the user to remind you", text)
                    self.assertIn("If you cannot follow up automatically, tell the user", text)
        result = await self.call("send_message", session_id=self.sid, text="test")
        self.assertIn("follow up automatically", result["notification_hint"])
        self.assertIn("then call read_session", result["notification_hint"])
        self.sent.assert_called_once()

    async def test_client_guidance_and_screen_privacy(self):
        self.enable_alerts()
        for tool in await self.server.list_tools():
            if tool.name in ("spawn_agent", "send_message", "ask_helper", "follow_up"):
                assert tool.description is not None
                self.assertIn("wait_for_session", tool.description)
                self.assertIn("notify_when_done", tool.description)
        result = await self.call("read_session", session_id=self.sid)
        self.assertIsNone(result["screen"])
        self.assertIn("include_screen=true", result["screen_hint"])
        receipt = await self.call("send_message", session_id=self.sid, text="test")
        self.assertIn("No automatic client notification", receipt["notification_hint"])
        self.assertIn("notify_when_done", receipt["notification_hint"])
        self.assertIn("cmux screen", receipt["recovery"]["attempts"])

    async def test_unknown_session_uses_alternate_views_without_returning_raw_text(self):
        for adapter, fallback in [(cmux, "rendered_screen"), (herdr, "prompt_view")]:
            tab = Terminal("herdr" if adapter is herdr else "cmux", "pane", "work", True)
            self.live[self.sid] = (replace(self.agent, terminal=tab, state="unknown"), self.root)
            with (
                patch.object(adapter, "screen", side_effect=ValueError("unavailable")),
                patch.object(adapter, fallback, return_value=MENU),
            ):
                details = await self.call("read_session", session_id=self.sid, include_screen=True)
            self.assertEqual(details["state"], "needs_input")
            self.assertFalse(details["can_send"])
            self.assertTrue(details["recovery"]["needs_user"])
            self.assertGreaterEqual(len(details["recovery"]["attempts"]), 2)
            self.assertNotIn("Private screen", json.dumps(details))
            self.assertIsNone(details["screen"])
        self.sent.assert_not_called()

    async def test_automatic_inspection_uses_installed_clis_in_order_for_both_adapters(self):
        env = install_stubs(self.root)
        env.pop("HOME")
        env["TEST_OBSERVATIONS"] = '{"claude":"UNAVAILABLE","codex":"WORKING","agy":"MENU"}'
        self.enterContext(patch.dict(os.environ, env))
        self.screen.return_value = ""
        args = {"session_id": self.sid, "text": "private task"}
        result = await self.call("send_message", **args)
        self.assertEqual(result["delivery"], "queued")
        self.assertEqual(result["recovery"]["helper_delivery"], "started")
        sid = result["recovery"]["helper_session_id"]
        answer = await self.call("wait_for_session", session_id=sid, timeout_seconds=5)
        self.assertEqual(answer["helper_attempts"], ["claude unavailable", "codex reported"])
        self.assertIn("busy", answer["replies"][0]["text"])
        self.assertEqual(self.sent.call_count, 1)
        again = await self.call("send_message", **args)
        self.assertFalse(again["recovery"]["helper_session_id"])
        self.assertEqual(len(self.hub.direct.jobs), 1)

        path = self.config / "helpers.toml"
        path.write_text('screen_helpers = ["agy", "codex"]')
        path.chmod(0o600)
        self.server = build_server(self.hub)
        other = replace(self.agent, uid="other", terminal=Terminal("herdr", "tab", "work", True))
        self.live[other.id] = (other, self.root)
        with (
            patch.object(herdr, "message", side_effect=DeliveryUnconfirmed("Unconfirmed")),
            patch.object(herdr, "screen", return_value=""),
            patch.object(herdr, "prompt_view", return_value=""),
        ):
            receipt = await self.call("send_message", session_id=other.id, text="private task")
        self.assertEqual(receipt["delivery"], "unknown")
        sid = receipt["recovery"]["helper_session_id"]
        answer = await self.call("wait_for_session", session_id=sid, timeout_seconds=5)
        self.assertEqual(answer["helper_attempts"], ["agy reported"])
        self.assertIn("menu", answer["replies"][0]["text"])

    async def test_missing_clis_disabled_helpers_and_invalid_settings(self):
        self.screen.return_value = ""
        args = {"session_id": self.sid, "text": "test"}
        result = await self.call("send_message", **args)
        self.assertIn("No configured helper CLI", result["recovery"]["next_step"])
        self.assertFalse(self.hub.direct.jobs)
        path = self.config / "helpers.toml"
        path.touch(mode=0o600)
        for config in ("computer_use = false", "screen_helpers = []"):
            path.write_text(config)
            self.server = build_server(self.hub)
            result = await self.call("send_message", **args)
            self.assertNotIn("screen helper lookup", result["recovery"]["attempts"])
        for invalid in ('"other"', '"agy", "agy"', '"claude", "codex/helper"'):
            path.write_text(f"screen_helpers = [{invalid}]")
            with self.assertRaisesRegex(ValueError, "Invalid helpers configuration"):
                build_server(self.hub)

    async def test_automatic_helper_is_read_only_scoped_and_throttled(self):
        helper = replace(self.agent, uid="helper", terminal=Terminal("cmux", "other", "work", True))
        path = self.config / "helpers.toml"
        path.write_text(f'screen_helpers = ["{helper.id}"]')
        path.chmod(0o600)
        self.server = build_server(self.hub)
        self.live[helper.id] = (helper, self.root.parent)
        args = {"session_id": self.sid, "text": "private task"}
        self.screen.return_value = ""
        queued = self.sent.return_value
        self.sent.side_effect = [
            queued,
            queued,
            queued,
            {"session_id": helper.id, "delivery": "read"},
            queued,
        ]
        await self.call("send_message", **args)
        self.live[helper.id] = (helper, self.root)
        with patch.object(cmux, "input_state", return_value={"agent": True, "state": "draft"}):
            blocked = await self.call("send_message", **args)
        self.assertEqual(blocked["recovery"]["needs_user"], "possible draft")
        result = await self.call("send_message", **args)
        self.assertEqual(result["delivery"], "queued")
        self.assertEqual(result["recovery"]["helper_delivery"], "read")
        target, text = self.sent.call_args.args
        self.assertEqual(target, helper)
        self.assertIn("Never type", text)
        self.assertNotIn("private task", text)
        await self.call("send_message", **args)
        self.assertEqual(self.sent.call_count, 5)

    async def test_helper_is_scoped_and_never_gets_the_screen(self):
        helper = replace(self.agent, uid="helper", terminal=Terminal("cmux", "other", "work", True))
        for member, root in [
            (self.agent, self.root),
            (helper, self.root.parent),
            (replace(helper, state="working"), self.root),
        ]:
            self.live[member.id] = (member, root)
            with self.assertRaises(ToolError):
                await self.call("ask_helper", session_id=self.sid, helper_session_id=member.id)
        self.sent.assert_not_called()
        self.live[helper.id] = (helper, self.root)
        self.screen.return_value = "› Private draft"
        self.sent.return_value = {"delivery": "read", "session_id": helper.id}
        receipt = await self.call("ask_helper", session_id=self.sid, helper_session_id=helper.id)
        self.assertEqual(receipt["session_id"], helper.id)
        self.assertIn("wait_for_session", receipt["notification_hint"])
        self.sent.assert_called_once()
        target, text = self.sent.call_args.args
        self.assertEqual(target, helper)
        self.assertIn("Preserve drafts", text)
        self.assertIn(self.sid, text)
        self.assertNotIn("Private draft", text)

    async def test_menu_helper_rechecks_explicit_choice_and_refuses_approvals(self):
        helper = replace(self.agent, uid="helper", terminal=Terminal("cmux", "other", "work", True))
        self.live[helper.id] = (helper, self.root)
        choice = {
            "session_id": self.sid,
            "helper_session_id": helper.id,
            "question": "Which format?",
            "choice": "JSON",
        }
        menu = MENU.replace("Private screen", "Which format?")
        self.screen.side_effect = lambda *args: menu if args[-1] == "surface" else "› "
        (item,) = (await self.call("what_needs_me"))["items"]
        self.assertEqual(item["options"], ["Text", "JSON"])
        self.assertEqual(item["question"], choice["question"])
        for args in ({"choice": "other"}, {"question": "Changed?"}, {"choice": None}):
            with self.assertRaises(ToolError):
                await self.call("ask_helper", **(choice | args))
        original = menu
        for prompt in ("Allow execution?", "Do you trust these files?", "Approve changes?"):
            menu = original.replace("Which format?", prompt)
            with self.assertRaises(ToolError):
                await self.call("ask_helper", **(choice | {"question": prompt}))
        self.sent.assert_not_called()
        menu = original
        self.sent.return_value = {"delivery": "read", "session_id": helper.id}
        answer = await self.call("ask_helper", **choice)
        self.assertIn("Help request only", answer["delivery_note"])
        self.assertIn('"choice": "JSON"', self.sent.call_args.args[1])
        self.assertIn("Stop on a mismatch", self.sent.call_args.args[1])

    async def test_alerts_wait_for_stable_input_and_deduplicate_across_restart(self):
        alerts = self.enable_alerts()
        with patch("agent_remote_mcp.notifications.send") as send:
            self.screen.return_value = MENU
            alerts.check()
            send.assert_not_called()
            alerts.next_check = 0
            alerts.check()
            send.assert_called_once()
            self.assertIn("example · Example · Needs terminal choice", send.call_args.args[2])
            self.assertNotIn("Private screen", str(send.call_args))
            alerts = self.enable_alerts()
            for _ in range(2):
                alerts.next_check = 0
                alerts.check()
            send.assert_called_once()
            self.screen.return_value = "› "
            alerts.next_check = 0
            alerts.check()
            self.screen.return_value = MENU
            for _ in range(2):
                alerts.next_check = 0
                alerts.check()
            self.assertEqual(send.call_count, 2)

    async def test_late_alerts_batch_retry_and_stop_on_pickup(self):
        alerts = self.enable_alerts()
        await self.call("send_message", session_id=self.sid, text="Test")
        inbox = Decisions(self.hub, None)
        ticket = inbox.request(self.sid, "Which?", [], None, False, None)
        inbox.answer(ticket["id"], "Test")
        with patch("agent_remote_mcp.notifications.send") as send:
            alerts.check()
            send.assert_not_called()
            with database() as db:
                db.execute("UPDATE followups SET created=0")
                db.execute("UPDATE decisions SET answered=1")
            send.side_effect = OSError
            alerts.next_check = 0
            alerts.check()
            send.side_effect = None
            alerts.next_check = 0
            alerts.check()
            self.assertEqual(send.call_count, 2)
            self.assertIn("example · Example · Message still queued", send.call_args.args[2])
            self.assertIn("Answer unconfirmed", send.call_args.args[2])
            alerts.next_check = 0
            alerts.check()
            self.assertEqual(send.call_count, 2)
            inbox.pickup(ticket["id"], ticket["token"], False)
            inbox.pickup(ticket["id"], ticket["token"], True)
            self.original["state"] = "read"
            self.assertEqual((await self.call("what_needs_me"))["count"], 0)

    async def test_optional_launch_guide_and_read_only_boundary(self):
        settings = self.config / "helpers.toml"
        settings.write_text("guide_agents = true\ncomputer_use = false")
        settings.chmod(0o600)
        self.server = build_server(self.hub, decision_cli=CLI)
        self.assertNotIn("ask_helper", {t.name for t in await self.server.list_tools()})
        with patch.object(cmux, "spawn", return_value=self.agent) as launch:
            await self.call("spawn_agent", project="example", agent="codex", task="Test")
            self.assertIn(CLI, launch.call_args.args[2])
            self.assertIn("needs_local_presence", launch.call_args.args[2])
        restricted = build_server(self.hub, read_only=True)
        self.assertTrue(
            {"ask_helper", "follow_up", "what_needs_me"}.isdisjoint(
                t.name for t in await restricted.list_tools()
            )
        )
        with self.assertRaisesRegex(ValueError, "allow_manual"):
            build_server(
                self.hub,
                notifications=Notifications(
                    self.hub,
                    Config(
                        notify_on_attention=True,
                        notifiers=[Command(type="command", argv=["/bin/echo"])],
                    ),
                ),
            )

    def monitor(self):
        command = Command(type="command", argv=["/bin/echo"], allow_manual=True)
        config = Config(
            notifiers=[command], notify_on_completion=True, notify_on_delivery=True, auto_wake=True
        )
        alerts = Notifications(self.hub, config)
        self.server = build_server(self.hub, notifications=alerts)
        return alerts

    async def test_event_cursor_separates_clients_roots_and_control_access(self):
        page = await self.call("what_needs_me")
        history = Decisions(self.hub, None)
        for n in range(26):
            history.record("example", self.sid, "notification", str(n))
        args = {"after": page["event_cursor"], "timeout_seconds": 0}
        first = await self.call("wait_for_events", **args)
        self.assertEqual(first, await self.call("wait_for_events", **args))
        self.assertEqual([e["summary"] for e in first["events"]], [str(n) for n in range(25)])
        second = await self.call("wait_for_events", after=first["cursor"], timeout_seconds=0)
        self.assertEqual([e["summary"] for e in second["events"]], ["25"])
        self.assertTrue((await self.call("wait_for_events", timeout_seconds=0))["timed_out"])
        other = self.root / "other" / "example"
        other.mkdir(parents=True)
        self.server = build_server(Sessions({"example": other}))
        self.assertFalse((await self.call("wait_for_events", **args))["events"])
        restricted = build_server(self.hub, read_only=True)
        self.assertNotIn("wait_for_events", {t.name for t in await restricted.list_tools()})

    async def test_multi_agent_monitor_survives_restart_without_idle_or_menu_noise(self):
        alerts = self.monitor()
        other = replace(self.agent, uid="other", terminal=Terminal("herdr", "pane", "work", True))
        self.live[other.id] = (other, self.root)
        with (
            patch("agent_remote_mcp.notifications.send") as send,
            patch.object(herdr, "screen", return_value="› ") as view,
        ):
            alerts.check()
            send.assert_not_called()
            for s in (other, self.agent):
                self.live[s.id] = (replace(s, state="working"), self.root)
            alerts.next_check = 0
            alerts.check()
            alerts = self.monitor()
            self.live[self.sid] = (self.agent, self.root)
            self.live[other.id] = (other, self.root)
            view.return_value = MENU
            alerts.check()
            alerts.next_check = 0
            alerts.check()
            send.assert_not_called()
            events = (await self.call("wait_for_events", after=0, timeout_seconds=0))["events"]
            self.assertEqual(
                [(e["session_id"], e["kind"]) for e in events],
                [(self.sid, "completed"), (other.id, "input")],
            )

    async def test_background_wake_checks_original_never_resends_and_persists_receipt(self):
        alerts = self.monitor()
        result = await self.call("send_message", session_id=self.sid, text="Private task")
        with database() as db:
            db.execute("UPDATE followups SET created=created-20")
        with (
            patch.object(cmux, "foreground", return_value=True),
            patch.object(
                self.hub, "retry_wake", return_value={"delivery": "read", "session_id": self.sid}
            ) as wake,
            patch("agent_remote_mcp.notifications.send") as send,
        ):
            (row,) = (await self.call("what_needs_me"))["items"]
            self.assertGreaterEqual(row["age_seconds"], 20)
            self.assertTrue(row["waiting_for"])
            wake.assert_not_called()
            alerts.check()
            self.monitor().check()
            wake.assert_called_once_with(self.sid, self.root, "surface", self.ticket)
            self.sent.assert_called_once()
            send.assert_not_called()
            (event,) = (await self.call("wait_for_events", after=0, timeout_seconds=0))["events"]
            self.assertEqual((event["kind"], event["message_id"]), ("read", result["message_id"]))
            self.assertFalse((await self.call("what_needs_me"))["items"])

    async def test_no_nudge_until_unblocked_and_bounded_retries(self):
        self.monitor()
        await self.call("send_message", session_id=self.sid, text="Task")
        with database() as db:
            db.execute("UPDATE followups SET created=created-30")
        with (
            patch.object(cmux, "foreground", return_value=True),
            patch.object(
                self.hub, "retry_wake", return_value={"delivery": "queued", "session_id": self.sid}
            ) as wake,
        ):
            self.live[self.sid] = (replace(self.agent, state="working"), self.root)
            self.monitor().check()
            self.live[self.sid] = (self.agent, self.root)
            with patch.object(
                cmux,
                "input_state",
                return_value={"agent": True, "state": "draft", "blocks_typing": True},
            ):
                self.monitor().check()
                (row,) = (await self.call("what_needs_me"))["items"]
                self.assertIn("draft", row["waiting_for"])
            self.original["sender_surface_id"] = "other"
            self.monitor().check()
            self.original["sender_surface_id"] = "source"
            wake.assert_not_called()
            self.monitor().check()
            self.monitor().check()
            wake.assert_called_once()
            for _ in range(2):
                with database() as db:
                    db.execute("UPDATE attention_alerts SET sent=sent-46")
                self.monitor().check()
            self.assertEqual(wake.call_count, 2)
            self.sent.assert_called_once()

    async def test_receipts_and_legacy_success_retries_stay_in_the_event_stream(self):
        service = self.monitor()
        await self.call("send_message", session_id=self.sid, text="Task")
        self.original["state"] = "delivered"
        self.assertFalse((await self.call("what_needs_me"))["items"])
        with database() as db:
            for kind in ("completed", "read"):
                Decisions(self.hub, None).event(db, str(self.root), self.sid, kind, kind, push=True)
            db.execute("UPDATE events SET push_after=0")
        with patch("agent_remote_mcp.notifications.send") as send:
            service.check()
            self.monitor().check()
            send.assert_not_called()
        with database() as db:
            self.assertEqual(db.execute("SELECT count(push_after) FROM events").fetchone()[0], 0)
        events = (await self.call("wait_for_events", after=0, timeout_seconds=0))["events"]
        self.assertEqual([e["kind"] for e in events], ["delivered", "completed", "read"])

    async def test_failure_retries_with_project_and_subject_only(self):
        service = self.monitor()
        self.live[self.sid] = (replace(self.agent, state="working"), self.root)
        service.check()
        self.live[self.sid] = (replace(self.agent, state="failed"), self.root)
        with patch("agent_remote_mcp.notifications.send", side_effect=OSError) as send:
            self.monitor().check()
            self.monitor().check()
            send.assert_called_once()
            with database() as db:
                db.execute("UPDATE events SET push_after=0")
            send.side_effect = None
            self.monitor().check()
            self.monitor().check()
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[2], "example · Example · Turn failed")

    async def test_queued_message_waits_quietly_while_agent_works(self):
        alerts = self.enable_alerts()
        await self.call("send_message", session_id=self.sid, text="Task")
        with database() as db:
            db.execute("UPDATE followups SET created=0")
        self.live[self.sid] = (replace(self.agent, state="working"), self.root)
        with patch("agent_remote_mcp.notifications.send") as send:
            alerts.check()
            send.assert_not_called()
            self.live[self.sid] = (self.agent, self.root)
            alerts.next_check = 0
            alerts.check()
            send.assert_called_once()
            self.assertIn("Message still queued", send.call_args.args[2])

    async def test_requested_push_is_not_followed_by_a_completion(self):
        service = self.monitor()
        self.live[self.sid] = (replace(self.agent, state="working"), self.root)
        service.check()
        with patch("agent_remote_mcp.notifications.send") as send:
            await self.call("notify_user", session_id=self.sid, message="Review ready")
            self.live[self.sid] = (self.agent, self.root)
            service.next_check = 0
            service.check()
            self.monitor().check()
            send.assert_called_once()
            self.assertIn("example", send.call_args.args[1])
            events = (await self.call("wait_for_events", after=0, timeout_seconds=0))["events"]
            self.assertEqual([e["kind"] for e in events], ["notification", "completed"])

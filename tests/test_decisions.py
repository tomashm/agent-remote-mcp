import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError

from agent_remote_mcp import cmux, herdr
from agent_remote_mcp.backend import Live, Terminal, choice_visible
from agent_remote_mcp.decisions import Decisions
from agent_remote_mcp.direct import Job
from agent_remote_mcp.notifications import Command, Config, Notifications
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions, describe

MENU = "Choose a format\n❯ 1. Text\n  2. JSON\nEnter to select · Esc to cancel"


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(home)}))
        self.root = home / "project"
        self.root.mkdir()
        self.hub = Sessions({"project": self.root})
        self.job = Job("agy", self.root, "Build", state="idle")
        self.hub.direct.jobs[self.job.id] = self.job
        self.enterContext(patch.object(self.hub, "external", return_value=({}, [])))
        self.server = build_server(self.hub)
        self.inbox = Decisions(self.hub, None)
        self.db = home / ".config/agent-remote-mcp/decisions.sqlite3"

    async def call(self, name, **args):
        result = await self.server.call_tool(name, args)
        assert isinstance(result, tuple)
        return result[1]

    async def request(self, question="Choose a format?", **kwargs):
        return await self.call(
            "request_decision",
            session_id=self.job.id,
            question=question,
            options=["Text", "JSON"],
            **kwargs,
        )

    async def test_notification_order_scope_and_restart(self):
        dest = Command(type="command", argv=["/bin/echo"], allow_manual=True)
        notifier = Notifications(self.hub, Config(notifiers=[dest]))
        self.server = build_server(self.hub, notifications=notifier)
        with patch("agent_remote_mcp.notifications.send") as send:
            first = await self.request(recommendation="Text", details="Short output.")
            self.assertEqual(first["notification"], "command_completed")
            send.assert_called_once_with(dest, "project · Decision needed", "Choose a format?")
            send.side_effect = OSError("private")
            second = await self.request("Sign in locally?", needs_local_presence=True)
            send.assert_called_with(dest, "project · Needed at the computer", "Sign in locally?")
        self.assertEqual(second["notification"], "failed")
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        self.server = build_server(Sessions(self.hub.roots))
        page = await self.call("list_decisions", limit=1)
        self.assertEqual(page["count"], 2)
        (row,) = page["decisions"]
        self.assertEqual(row["id"], first["id"])
        self.assertEqual(row["session_id"], self.job.id)
        self.assertEqual(row["options"], ["Text", "JSON"])
        self.assertEqual(row["recommendation"], "Text")
        self.assertEqual(row["details"], "Short output.")
        self.assertTrue(row["created_at"])
        self.assertNotIn(first["token"], json.dumps(page))
        (row,) = (await self.call("list_decisions", offset=1))["decisions"]
        self.assertTrue(row["needs_local_presence"])
        self.assertEqual(row["notification"], "failed")
        self.assertNotIn("private", json.dumps(row))
        other = self.root / "other" / self.root.name
        other.mkdir(parents=True)
        self.server = build_server(Sessions({other.name: other}))
        self.assertEqual((await self.call("list_decisions"))["count"], 0)
        with self.assertRaises(ToolError):
            await self.call("answer_decision", id=first["id"], answer="JSON")
        with self.assertRaises(ToolError):
            await self.call(
                "wait_for_decision", id=first["id"], token=first["token"], timeout_seconds=0
            )

    async def test_only_requester_can_acknowledge_and_clear_an_answer(self):
        ticket = await self.request()
        self.assertEqual(ticket["notification"], "not_configured")
        args = {"id": ticket["id"], "token": ticket["token"], "timeout_seconds": 0}
        self.assertEqual((await self.call("wait_for_decision", **args))["status"], "open")
        with self.assertRaisesRegex(ToolError, "answer_decision"):
            await self.call("send_message", session_id=self.job.id, text="Text")
        for name, params in (
            ("list_sessions", {"state": "needs_input"}),
            ("read_session", {"session_id": self.job.id}),
        ):
            result = await self.call(name, **params)
            row = result["sessions"][0] if name == "list_sessions" else result
            self.assertEqual(row["state"], "needs_input")
            self.assertFalse(row["can_send"] or row["can_interrupt"])
        answer = await self.call("answer_decision", id=ticket["id"], answer="JSON")
        self.assertEqual(answer["status"], "queued")
        self.assertNotIn("token", answer)
        with self.assertRaises(ToolError):
            await self.call("wait_for_decision", **args, acknowledge=True)
        with self.assertRaises(ToolError):
            await self.call("wait_for_decision", id=ticket["id"], token="wrong", timeout_seconds=0)
        with patch("agent_remote_mcp.decisions.ACK_TIMEOUT", 0):
            (failed,) = (await self.call("list_decisions"))["decisions"]
            self.assertEqual((failed["status"], failed["failure"]), ("failed", "No pickup"))
        self.server = build_server(Sessions(self.hub.roots))
        received = await self.call("wait_for_decision", **args)
        self.assertEqual((received["status"], received["answer"]), ("delivered", "JSON"))
        self.assertEqual((await self.call("list_decisions"))["decisions"], [received])
        with patch("agent_remote_mcp.decisions.ACK_TIMEOUT", 0):
            (late,) = (await self.call("list_decisions"))["decisions"]
            self.assertEqual((late["status"], late["failure"]), ("failed", "No acknowledgement"))
        read = await self.call("wait_for_decision", **args, acknowledge=True)
        self.assertEqual(read["status"], "read")
        self.assertTrue(read["read_at"] and read["answered_at"] and read["delivered_at"])
        self.assertEqual((await self.call("list_decisions"))["count"], 0)
        self.assertEqual(
            (await self.call("list_decisions", include_read=True))["decisions"], [read]
        )
        self.assertEqual(await self.call("answer_decision", id=ticket["id"], answer="JSON"), read)

    async def test_competing_answers_and_tickets_stay_separate(self):
        one, two = await self.request(), await self.request()
        waiter = asyncio.create_task(self.inbox.wait(one["id"], one["token"], 3, False))
        results = await asyncio.gather(
            *(
                asyncio.to_thread(self.inbox.answer, one["id"], choice)
                for choice in ("Text", "JSON")
            ),
            return_exceptions=True,
        )
        (saved,) = [r for r in results if isinstance(r, dict)]
        self.assertEqual(sum(isinstance(r, ValueError) for r in results), 1)
        self.assertEqual((await waiter)["answer"], saved["answer"])
        with self.assertRaises(ValueError):
            self.inbox.pickup(one["id"], two["token"], True)
        self.assertEqual(self.inbox.pickup(two["id"], two["token"], False)["status"], "open")

    async def test_rejects_invalid_requests_and_unsafe_storage(self):
        for params in (
            {"session_id": "missing"},
            {"options": ["a", " a "]},
            {"options": [" "]},
            {"question": "\x00"},
            {"options": ["x" * 301]},
            {"options": list(map(str, range(13)))},
        ):
            with self.subTest(params=params), self.assertRaises(ToolError):
                await self.call(
                    "request_decision",
                    **({"session_id": self.job.id, "question": "What?", "options": []} | params),
                )
        self.assertFalse(self.db.exists())
        await self.request()
        self.db.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            self.inbox.listing(False, 0, 1)


class MenuTests(unittest.TestCase):
    def test_only_current_choices_override_idle(self):
        self.assertTrue(choice_visible(MENU))
        self.assertTrue(choice_visible("❯ 1. Text\n  2. JSON\nEsc to cancel · Tab to amend"))
        self.assertTrue(
            choice_visible("› 1. Continue\n  2. Cancel\nPress enter to confirm or esc to cancel")
        )
        self.assertFalse(choice_visible(MENU + "\n› a draft"))
        self.assertFalse(choice_visible("Enter to select · Esc to cancel"))
        self.assertFalse(choice_visible("❯ an ordinary draft"))
        for adapter in ("cmux", "herdr"):
            with (
                self.subTest(adapter=adapter),
                patch.object(
                    cmux,
                    "input_state",
                    return_value={"agent": True, "state": "empty", "lifecycle": "idle"},
                ),
                patch.object(cmux, "run", return_value=MENU),
                patch.object(herdr, "screen", return_value=MENU),
            ):
                root = Path.cwd()
                agent = Live(
                    "codex",
                    "example",
                    root,
                    "Review",
                    "idle",
                    terminal=Terminal(adapter, "pane", "workspace", True),
                )
                row = describe(agent, root)
                self.assertEqual(row["state"], "needs_input")
                self.assertFalse(row["can_send"] or row["can_interrupt"])

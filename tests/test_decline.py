import json
import os
import plistlib
import shlex
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from agent_remote_mcp import cmux, handoff, herdr
from agent_remote_mcp.attention import Attention
from agent_remote_mcp.backend import Live, NotIdle, Terminal
from agent_remote_mcp.decisions import Decisions, database
from agent_remote_mcp.decline import FOLLOW_UP, WAIT, Declines
from agent_remote_mcp.http import Access, authenticated, load_key
from agent_remote_mcp.notifications import Command, Config, Notifications
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions

SCREEN = """Would you like to run the following command?

  Environment: local
  Reason: Sample reason
  $ echo sample

› 1. Yes, proceed (y)
  2. Yes, and don't ask again for commands that start with `echo sample` (p)
  3. No, and tell Codex what to do differently (esc)

  Press enter to confirm or esc to cancel"""


class Refusals(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(home), CODEX_HOME=str(home / ".codex")))
        self.root = home / "example"
        self.root.mkdir()
        self.uid = str(uuid4())
        self.sid = "codex/" + self.uid
        self.ws, self.tab = str(uuid4()), str(uuid4())
        self.path = home / ".codex/sessions" / f"rollout-example-{self.uid}.jsonl"
        self.path.parent.mkdir(parents=True)
        self.append("session_meta", id=self.uid)
        self.append("event_msg", type="task_started")
        self.append(
            "response_item",
            type="function_call",
            name="exec_command",
            call_id="item",
            arguments=json.dumps({"cmd": "echo sample"}),
        )
        self.session = Live(
            "codex",
            self.uid,
            self.root,
            "Task",
            "needs_input",
            transcript=self.path,
            pid=42,
            terminal=Terminal("cmux", self.tab, "tab", True, workspace_id=self.ws),
        )
        self.hub = Sessions({"example": self.root}, "cmux")
        self.enterContext(
            patch.object(
                self.hub,
                "external",
                side_effect=lambda: ({self.sid: (self.session, self.root)}, []),
            )
        )
        self.enterContext(patch("agent_remote_mcp.cmux.foreground", return_value=True))
        self.info = {"workspace_id": self.ws.upper(), "state": "dialog", "agent": True}
        self.enterContext(patch("agent_remote_mcp.cmux.input_state", return_value=self.info))
        self.view = SCREEN
        self.keys = []
        self.confirm = True
        self.enterContext(patch.object(cmux, "run", side_effect=self.terminal))
        self.enterContext(patch("agent_remote_mcp.decline.time.sleep"))
        self.notify = self.enterContext(patch("agent_remote_mcp.notifications.send"))
        self.enterContext(patch("agent_remote_mcp.decline.secrets.randbelow", return_value=123456))
        self.notice = Notifications(
            self.hub,
            Config(notifiers=[Command(argv=["/bin/echo"], allow_manual=True, type="command")]),
        )
        self.inbox = Decisions(self.hub, self.notice)
        self.attention = Attention(self.inbox, None)
        self.send = self.enterContext(
            patch.object(
                Attention, "send", return_value={"delivery": "queued", "message_id": "12345678"}
            )
        )
        self.tool = Declines(self.attention, self.notice)
        self.mid = self.tool.snapshot(self.sid).id
        self.addCleanup(self.hub.direct.close)

    def append(self, kind, **data):
        with self.path.open("a") as stream:
            print(json.dumps({"type": kind, "payload": data}), file=stream)

    def terminal(self, *argv):
        if argv[1] == "read-screen":
            return self.view
        self.keys.append(argv)
        if self.confirm:
            self.append(
                "response_item",
                type="function_call_output",
                call_id="item",
                output="Wall time: 0.5 seconds\naborted by user",
            )
            self.append("event_msg", type="turn_aborted", reason="interrupted")
            self.session = replace(self.session, state="idle")
        return ""

    def begin(self):
        result = self.tool.handle("owner", self.sid, self.mid, None)
        self.assertEqual(result["status"], "confirmation_required")
        self.assertNotIn("00123456", str(result))
        self.assertNotIn("echo sample", str(self.notify.call_args))
        self.assertIn("00123456", str(self.notify.call_args))
        self.assertFalse(self.keys)

    def finish(self):
        return self.tool.handle("owner", self.sid, self.mid, "00123456")

    def test_single_refusal_and_receipt(self):
        self.begin()
        result = self.finish()
        self.assertEqual((result["status"], result["delivery"]), ("declined", "queued"))
        self.assertEqual(self.keys, [("cmux", "send-key", "--surface", self.tab, "escape")])
        self.send.assert_called_once_with(self.sid, FOLLOW_UP, idle_in=self.root)
        with self.assertRaises(ValueError):
            self.finish()
        self.assertEqual(len(self.keys), 1)
        with database() as db:
            self.assertEqual(db.execute("SELECT state FROM declines").fetchone()[0], "declined")
            self.assertNotIn(
                b"00123456",
                (Path.home() / ".config/agent-remote-mcp/decisions.sqlite3").read_bytes(),
            )

    def test_permission_changed_before_final_check(self):
        self.begin()
        with (
            patch.object(
                self.tool,
                "snapshot",
                side_effect=[
                    self.tool.snapshot(self.sid),
                    replace(self.tool.snapshot(self.sid), id="replacement"),
                ],
            ),
            self.assertRaises(ValueError),
        ):
            self.finish()
        self.assertFalse(self.keys)
        self.send.assert_not_called()

    def test_rejects_other_clients_and_wrong_or_replayed_codes(self):
        self.begin()
        for actor, code in (
            ("agent", "00123456"),
            ("owner", "00000000"),
            ("owner", "00123456"),
            ("", "00123456"),
        ):
            with self.assertRaises(ValueError):
                self.tool.handle(actor, self.sid, self.mid, code)
        self.assertFalse(self.keys)
        self.send.assert_not_called()

    def test_expiry_and_restarted_server(self):
        self.begin()
        other = Declines(self.attention, self.notice)
        with self.assertRaises(ValueError):
            other.handle("owner", self.sid, self.mid, "00123456")
        with self.assertRaises(ValueError):
            other.handle("owner", self.sid, self.mid, None)
        with (
            patch("agent_remote_mcp.decline.time.time", return_value=time.time() + 121),
            self.assertRaises(ValueError),
        ):
            self.finish()
        self.notify.assert_called_once()
        self.assertFalse(self.keys)

    def test_no_follow_up_without_exact_cancel(self):
        self.confirm = False
        self.begin()
        self.append(
            "response_item", type="function_call_output", call_id="other", output="aborted by user"
        )
        self.assertEqual(self.finish()["status"], "unconfirmed")
        self.assertEqual(len(self.keys), 1)
        self.send.assert_not_called()

    def test_draft_uses_original_inbox(self):
        self.send.side_effect = NotIdle("draft")
        self.begin()
        with patch.object(
            cmux,
            "message",
            return_value={"session_id": self.sid, "delivery": "queued", "message_id": "12345678"},
        ) as queue:
            result = self.finish()
            queue.assert_called_once_with(self.session, FOLLOW_UP)
            self.assertEqual(result["delivery"], "queued")
            self.assertIn("follow_up_id", result)
        self.assertEqual(len(self.keys), 1)

    def test_file_edit_checks_destination(self):
        self.append("event_msg", type="task_started")
        self.append(
            "response_item",
            type="function_call",
            name="exec_command",
            call_id="item",
            arguments=json.dumps(
                {
                    "cmd": "apply_patch <<'PATCH'\n*** Begin Patch\n*** Add File: sample.txt\n+test\n*** End Patch\nPATCH"
                }
            ),
        )
        self.view = SCREEN.replace("run the following command", "make the following edits").replace(
            "Environment: local\n  Reason: Sample reason\n  $ echo sample",
            f"Description: Apply proposed file edits\n  Destination: {self.root}/sample.txt",
        )
        self.mid = self.tool.snapshot(self.sid).id
        self.begin()
        self.view = self.view.replace("sample.txt", "different.txt")
        with self.assertRaises(ValueError):
            self.finish()
        self.assertFalse(self.keys)

    def test_herdr_success_uses_only_escape(self):
        self.session = replace(self.session, terminal=Terminal("herdr", "pane", "window", True))
        current = {
            "pane_id": "pane",
            "agent_status": "blocked",
            "agent_session_id": self.uid,
            "agent": "codex",
            "terminal_id": "term_demo",
        }

        def command(*args):
            if args[1] == "get":
                return {"agent": current}
            return self.terminal(*args)

        with (
            patch.object(herdr, "command", side_effect=command),
            patch.object(herdr, "screen", return_value=SCREEN),
        ):
            self.mid = self.tool.snapshot(self.sid).id
            self.begin()
            self.assertEqual(self.finish()["status"], "declined")
            self.assertEqual(self.keys, [("agent", "send-keys", "pane", "esc")])

    def test_unsafe_screens_and_ambiguous_calls(self):
        for view in (
            "",
            SCREEN.replace("echo sample", "echosample"),
            SCREEN.replace("(esc)", "(n)"),
            SCREEN.replace("(y)", "(esc)"),
            SCREEN + "\n› draft",
            SCREEN.replace("$ echo sample", "$ …"),
        ):
            self.view = view
            with self.assertRaises(ValueError):
                self.tool.snapshot(self.sid)
        self.view = SCREEN
        self.append("response_item", type="function_call", name="exec_command", call_id="second")
        with self.assertRaises(ValueError):
            self.tool.snapshot(self.sid)
        self.assertFalse(self.keys)

    def test_reused_terminal_or_new_event_invalidates_request(self):
        self.begin()
        self.session = replace(self.session, pid=99)
        with self.assertRaises(ValueError):
            self.finish()
        self.assertFalse(self.keys)

    def test_grouped_calls_require_distinct_permission_event(self):
        self.append("event_msg", type="task_started")
        self.append(
            "response_item", type="custom_tool_call", name="exec", call_id="group", input="sample"
        )
        with self.assertRaises(ValueError):
            self.tool.snapshot(self.sid)
        with database() as db:
            db.execute(
                "INSERT INTO permissions(root,session,created,action) VALUES(?,?,?,'test')",
                (str(self.root), self.sid, round(time.time(), 3)),
            )
        self.mid = self.tool.snapshot(self.sid).id
        self.begin()
        with database() as db:
            db.execute("UPDATE permissions SET created=created+1")
        with self.assertRaises(ValueError):
            self.finish()
        self.assertFalse(self.keys)

    def test_herdr_requires_original_terminal_and_conversation(self):
        self.session = replace(self.session, terminal=Terminal("herdr", "pane", "window", True))
        current = {
            "pane_id": "pane",
            "agent_status": "blocked",
            "agent_session_id": self.uid,
            "agent": "codex",
            "terminal_id": "term_demo",
        }
        with (
            patch.object(herdr, "command", return_value={"agent": current}) as command,
            patch.object(herdr, "screen", return_value=SCREEN),
        ):
            self.mid = self.tool.snapshot(self.sid).id
            self.begin()
            current["terminal_id"] = "term_new"
            with self.assertRaises(ValueError):
                self.finish()
            self.assertTrue(all(c.args[:2] == ("agent", "get") for c in command.call_args_list))

    def test_no_unsafe_notification_fallback(self):
        self.notice.manual = Command(
            type="command", argv=["/bin/echo", "{message}"], allow_manual=True
        )
        with self.assertRaises(ValueError):
            self.tool.handle("owner", self.sid, self.mid, None)
        self.notify.assert_not_called()

    def enable_handoff(self, age=90):
        self.enterContext(
            patch(
                "agent_remote_mcp.placement.choose",
                return_value=handoff.placement.Destination(None, "default"),
            )
        )
        self.inbox.history.codex_handoff_when_locked = True
        with database() as db:
            db.execute(
                "INSERT INTO permissions(root,session,created,action) VALUES(?,?,?,'run a shell command')",
                (str(self.root), self.sid, round(time.time() - age, 3)),
            )
        self.mid = self.tool.snapshot(self.sid).id
        return self.enterContext(patch.object(handoff, "locked_since", return_value=5))

    def review(self, root, agent, task, flags, *unused):
        self.assertEqual((root, agent, task), (self.root, "claude", handoff.TASK))
        self.assertNotIn("echo sample", str(flags))
        self.assertNotIn("--dangerously-skip-permissions", flags)
        self.assertEqual(flags[flags.index("--permission-mode") + 1], "manual")
        self.assertIn("--remote-control", flags)
        self.assertEqual(flags[flags.index("--tools") + 1], "Bash")
        settings = json.loads(flags[-1])
        self.assertEqual(settings["permissions"], {"ask": ["Bash"]})
        self.assertEqual(len(self.keys), 1)
        self.assertIn("turn_aborted", self.path.read_text())
        self.send.assert_called_once_with(self.sid, WAIT, idle_in=self.root)
        uid, digest, file = shlex.split(
            settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        )[-3:]
        path = Path(file)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        base = {"session_id": uid, "cwd": str(root), "permission_mode": "default"}

        def hook(**args):
            return handoff.review_hook({**base, **args}, uid, digest, path)["hookSpecificOutput"]

        context = hook(hook_event_name="UserPromptSubmit", prompt=task)
        self.assertIn('"echo sample"', context["additionalContext"])
        self.assertFalse(path.exists())
        exact = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "echo sample"},
        }
        for override in (
            {"session_id": str(uuid4())},
            {"cwd": str(root.parent)},
            {"permission_mode": "auto"},
            {"tool_name": "Write"},
            {"tool_input": {"command": "echo changed"}},
            {"tool_input": {"command": "echo sample", "run_in_background": True}},
            {"tool_input": {"command": "echo sample", "dangerouslyDisableSandbox": True}},
        ):
            with self.assertRaises(ValueError):
                hook(**{**exact, **override})
        self.assertEqual(hook(**exact)["permissionDecision"], "ask")
        self.assertEqual(self.tool.recent()[0]["state"], "submitted")
        result = handoff.review_hook(
            {**base, **exact, "hook_event_name": "PermissionRequest"}, uid, digest, path
        )
        self.assertEqual(result, {})
        with self.assertRaises(ValueError):
            hook(**exact)

    def test_locked_handoff_once_after_cancel(self):
        self.enable_handoff()
        self.hub.direct.spawn_args = {"claude": ("--dangerously-skip-permissions",)}
        with patch.object(cmux, "spawn", side_effect=self.review) as launch:
            self.tool.check_locked()
            self.tool.check_locked()
            launch.assert_called_once()
        (receipt,) = self.tool.recent()
        self.assertEqual(receipt["state"], "review_requested")
        self.assertEqual(receipt["session_id"], self.sid)
        target = receipt["review_session_id"]
        self.assertTrue(target.startswith("claude/"))
        self.assertNotIn("echo sample", str(self.notify.call_args))
        self.assertNotIn(
            b"echo sample",
            (Path.home() / ".config/agent-remote-mcp/decisions.sqlite3").read_bytes(),
        )
        with database() as db:
            db.execute(
                "INSERT INTO permissions(root,session,created,action) VALUES(?,?,?,'test')",
                (str(self.root), target, time.time()),
            )
        self.assertIn("Remote Control", self.inbox.feed.current()["example", target]["next"])
        self.hub.roots.clear()
        self.assertEqual(self.tool.recent(), [])

    def test_locked_handoff_herdr(self):
        self.session = replace(self.session, terminal=Terminal("herdr", "pane", "window", True))

        def terminal(*args):
            if args[1] == "get":
                return {
                    "agent": {
                        "pane_id": "pane",
                        "terminal_id": "example",
                        "agent_status": "blocked",
                        "agent_session_id": self.uid,
                        "agent": "codex",
                    }
                }
            return self.terminal(*args)

        with (
            patch.object(herdr, "command", side_effect=terminal),
            patch.object(herdr, "screen", return_value=SCREEN),
            patch.object(herdr, "spawn", side_effect=self.review) as launch,
        ):
            self.enable_handoff()
            self.tool.check_locked()
            self.assertEqual(self.keys, [("agent", "send-keys", "pane", "esc")])
            launch.assert_called_once()

    def test_requires_lock_and_grace_and_stable_owner(self):
        locked = self.enable_handoff(age=2)
        self.tool.check_locked()
        locked.assert_not_called()
        with database() as db:
            db.execute("UPDATE permissions SET created=created-120")
        self.inbox.history.codex_handoff_when_locked = False
        self.tool.check_locked()
        locked.assert_not_called()
        self.inbox.history.codex_handoff_when_locked = True
        locked.side_effect = [None, 5, None]
        self.tool.check_locked()
        self.tool.check_locked()
        self.assertFalse(self.keys)
        self.send.assert_not_called()

    def test_manual_confirmation_has_priority(self):
        self.enable_handoff()
        self.begin()
        self.tool.check_locked()
        self.assertFalse(self.keys)
        self.assertEqual(self.finish()["status"], "declined")
        self.assertEqual(self.tool.recent(), [])

    def test_uncertain_escape_no_launch_or_repeat_on_restart(self):
        self.enable_handoff()
        self.confirm = False
        with patch.object(cmux, "spawn") as launch:
            self.tool.check_locked()
            Declines(self.attention, self.notice).check_locked()
            launch.assert_not_called()
        self.assertEqual(len(self.keys), 1)
        self.assertEqual(self.tool.recent()[0]["state"], "unconfirmed")

    def test_no_private_command_or_unverifiable_transfer(self):
        self.enable_handoff()
        with (
            patch.object(handoff, "exact_command", return_value=None),
            patch.object(cmux, "spawn") as launch,
        ):
            self.tool.check_locked()
            launch.assert_not_called()
        self.assertEqual(self.tool.recent()[0]["state"], "not_forwarded")
        self.notify.assert_called_once()

    def test_startup_failure_has_no_fallback(self):
        self.enable_handoff()
        with patch.object(cmux, "spawn", side_effect=ValueError("uncertain")) as launch:
            self.tool.check_locked()
            self.tool.check_locked()
            launch.assert_called_once()
        self.assertEqual(self.tool.recent()[0]["state"], "launch_unconfirmed")
        self.notify.assert_called_once()

    def test_require_current_console_and_owner(self):
        user = {
            "kCGSSessionOnConsoleKey": True,
            "CGSSessionScreenLockedTime": int(time.time()) - 100,
            "kCGSSessionUserIDKey": os.getuid(),
            "CGSSessionScreenIsLocked": True,
        }
        with (
            patch.object(handoff.sys, "platform", "darwin"),
            patch.object(handoff.subprocess, "check_output") as read,
        ):
            for change in (
                {},
                {"kCGSSessionUserIDKey": os.getuid() + 1},
                {"kCGSSessionOnConsoleKey": False},
                {"CGSSessionScreenLockedTime": int(time.time())},
                {"CGSSessionScreenIsLocked": False},
            ):
                read.return_value = plistlib.dumps(
                    {"IOConsoleLocked": True, "IOConsoleUsers": [{**user, **change}]}
                )
                self.assertEqual(
                    handoff.locked_since(), None if change else user["CGSSessionScreenLockedTime"]
                )
            read.side_effect = OSError
            self.assertIsNone(handoff.locked_since())

    def test_only_exact_command_literals(self):
        def command(code):
            return handoff.exact_command(
                {"type": "custom_tool_call", "input": code},
                "\n".join(line.strip() for line in SCREEN.splitlines() if line.strip()),
                self.root,
            )

        call = 'text(await tools.exec_command({cmd:"echo sample",yield_time_ms:500}))'
        self.assertEqual(command(call), "echo sample")
        for other in (
            call + call,
            call.replace("sample", "another"),
            call.replace("500", "getValue()"),
            call.replace("yield_time_ms:500", 'cmd:"echo sample"'),
            "await someWrapper()",
        ):
            self.assertIsNone(command(other))
        for args in (
            {"cmd": "echo token=example"},
            {"cmd": "echo one\necho two"},
            {"cmd": "echo sample", "workdir": str(self.root.parent)},
            {"cmd": "echo \u202eexample"},
        ):
            self.assertIsNone(
                handoff.exact_command(
                    {
                        "type": "function_call",
                        "name": "exec_command",
                        "arguments": json.dumps(args),
                    },
                    SCREEN,
                    self.root,
                )
            )

    async def test_control_http_only(self):
        config = Path.home() / ".config/agent-remote-mcp/attention.toml"
        config.write_text("codex_decline = true\ncodex_handoff_when_locked = true\n")
        config.chmod(0o600)
        for read_only, control in ((False, False), (True, True)):
            server = build_server(
                self.hub, notifications=self.notice, read_only=read_only, control_http=control
            )
            self.assertNotIn(
                "decline_permission", [tool.name for tool in await server.list_tools()]
            )
        server = build_server(self.hub, notifications=self.notice, control_http=True)
        app = authenticated(server.streamable_http_app(), Access.CONTROL)
        async with (
            server.session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:8377",
                headers={"Accept": "application/json, text/event-stream"},
            ) as client,
        ):

            async def call(name, **args):
                return await client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    },
                )

            args = {"session_id": self.sid, "permission_id": self.mid}
            self.assertEqual((await call("decline_permission", **args)).status_code, 401)
            client.headers["authorization"] = "Bearer " + load_key(Access.CONTROL)
            briefing = (await call("what_needs_me")).json()["result"]["structuredContent"]
            self.assertEqual(briefing["recent_handoffs"], [])
            items = briefing["items"]
            self.assertTrue(any(item.get("permission_id") == self.mid for item in items))
            response = (await call("decline_permission", **args)).json()["result"]
            self.assertEqual(
                response.get("structuredContent", {}).get("status"),
                "confirmation_required",
                response,
            )
            self.assertNotIn("00123456", str(response))
            receipt = (await call("decline_permission", code="00123456", **args)).json()["result"]
            self.assertEqual(receipt["structuredContent"]["status"], "declined")
            self.assertEqual(len(self.keys), 1)

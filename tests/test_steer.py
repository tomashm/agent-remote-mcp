import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from mcp.server.fastmcp.exceptions import ToolError

from agent_remote_mcp import cmux, steer, transcripts
from agent_remote_mcp.backend import Live, Terminal
from agent_remote_mcp.decisions import Decisions
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions


class SteeringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ, HOME=str(self.home), CLAUDE_CONFIG_DIR=str(self.home / ".claude")
            )
        )
        self.root = self.home / "example"
        self.root.mkdir()
        self.s = Live(
            "claude",
            str(uuid4()),
            self.root,
            "Agent",
            "working",
            pid=123,
            terminal=Terminal("cmux", "surface", "workspace", True),
        )
        self.hub = Sessions({"example": self.root}, "cmux")
        self.addCleanup(self.hub.direct.close)
        self.inbox = Decisions(self.hub, None)
        self.resolve = self.enterContext(
            patch.object(self.hub, "resolve", side_effect=lambda sid: (self.s, self.root))
        )
        self.path = transcripts.base_path("claude") / "sample" / (self.s.uid + ".jsonl")
        self.path.parent.mkdir(parents=True)
        self.path.touch()
        self.draft = ""
        self.keys = []
        self.inputs = self.enterContext(
            patch.object(
                cmux,
                "input_state",
                side_effect=lambda s: {
                    "state": "draft" if self.draft else "empty",
                    "agent": False,
                    "draft_length": len(self.draft),
                    "blocks_typing": bool(self.draft),
                },
            )
        )
        self.foreground = self.enterContext(patch.object(cmux, "foreground", return_value=True))
        self.command = self.enterContext(patch.object(steer, "run", side_effect=self.terminal))
        self.enterContext(patch.object(steer.time, "sleep"))
        self.text = "Check the other file"
        self.record = True

    def view(self):
        rule = "─" * 76
        return f"{rule}\n❯ {self.draft}\n{rule}\nEsc to interrupt"

    def terminal(self, *args):
        if "read-screen" in args:
            return self.view() if self.s.agent == "claude" else "─" * 76 + "\n> " + self.draft
        if "send" in args or "send-text" in args:
            self.draft = args[-1].removeprefix("\x1b[200~").removesuffix("\x1b[201~")
        else:
            self.keys.extend(args[-2:] if "send-keys" in args else args[-1:])
            if self.keys[-1] in ("ctrl+s", "alt+m") and self.record:
                self.append()
                self.draft = ""
        return ""

    def append(self, **extra):
        row = (
            {
                "type": "user",
                "sessionId": self.s.uid,
                "cwd": str(self.root),
                "promptSource": "queued",
                "message": {"role": "user", "content": self.text},
            }
            if self.s.agent == "claude"
            else {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": self.text}
        )
        with self.path.open("a") as f:
            print(json.dumps(row | extra), file=f)

    def send(self):
        return steer.send(self.inbox, self.s.id, self.text)

    async def test_control_tool_without_cmux_lifecycle_uses_verified_agent(self):
        result = await build_server(self.hub).call_tool(
            "steer_session", {"session_id": self.s.id, "text": self.text}
        )
        assert isinstance(result, tuple)
        self.assertEqual(result[1], {"session_id": self.s.id, "delivery": "recorded"})
        self.assertEqual(self.keys, ["ctrl+x", "ctrl+s"])
        self.assertEqual(self.draft, "")
        self.command.assert_any_call(
            "cmux", "send", "--surface", "surface", "--paste", "--", self.text
        )
        self.assertNotIn("--force", str(self.command.call_args_list))

    def test_old_input_echo_and_queue_are_not_receipts(self):
        self.append()
        self.record = False

        def event(*args):
            if args[-1] == "ctrl+s":
                self.append(type="queue-operation")
                self.append(type="assistant")
                self.append(isSidechain=True)
                self.append(sessionId=str(uuid4()))
                self.append(cwd=str(self.home))
            return self.terminal(*args)

        self.command.side_effect = event
        self.assertEqual(self.send()["delivery"], "unknown")
        self.assertEqual(self.keys, ["ctrl+x", "ctrl+s"])

    def test_herdr_uses_bracketed_paste_and_chord(self):
        self.s = replace(self.s, terminal=Terminal("herdr", "pane", "workspace", True))
        with (
            patch.object(steer.herdr, "checked_pane") as check,
            patch.object(steer.herdr, "prompt_view", side_effect=lambda _: self.view()),
        ):
            self.assertEqual(self.send()["delivery"], "recorded")
        self.assertEqual(check.call_count, 2)
        self.command.assert_any_call(
            "herdr", "pane", "send-text", "pane", "\x1b[200~" + self.text + "\x1b[201~"
        )
        self.assertEqual(self.keys, ["ctrl+x", "ctrl+s"])

    def test_agy_only_on_default_alternate_binding(self):
        self.s = replace(self.s, agent="agy")
        self.path = (
            transcripts.base_path("agy")
            / self.s.uid
            / ".system_generated/logs/transcript_full.jsonl"
        )
        self.path.parent.mkdir(parents=True)
        self.path.touch()
        config = transcripts.base_path("agy").parent
        self.assertEqual(self.send()["delivery"], "recorded")
        self.assertEqual(self.keys, ["alt+m"])
        self.command.reset_mock()
        (config / "settings.json").write_text('{"queuedMessages":"send-immediately"}')
        with self.assertRaises(ValueError):
            self.send()
        (config / "settings.json").write_text("{}")
        (config / "keybindings.json").write_text('{"prompt.submit_alternate":["ctrl+enter"]}')
        with self.assertRaises(ValueError):
            self.send()
        self.command.assert_not_called()

    async def test_no_commands_or_nonworking_targets(self):
        for text in (" /rename example", "!echo hello", "two\nlines", "a\x1bb", "x" * 90):
            with self.assertRaises(ToolError):
                await build_server(self.hub).call_tool(
                    "steer_session", {"session_id": self.s.id, "text": text}
                )
        for state in ("idle", "unknown", "needs_input"):
            self.s = replace(self.s, state=state)
            with self.assertRaises(ValueError):
                self.send()
        self.assertFalse(self.draft or self.keys)

    def test_draft_permission_and_foreground_guards(self):
        self.draft = "in progress"
        with self.assertRaises(ValueError):
            self.send()
        self.draft = ""
        self.foreground.return_value = False
        with self.assertRaises(ValueError):
            self.send()
        self.foreground.return_value = True
        self.inputs.side_effect = None
        self.inputs.return_value = {"waiting_on_human": True}
        with self.assertRaises(ValueError):
            self.send()
        self.inputs.return_value = {"state": "empty"}
        self.command.return_value = "Do you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel"
        self.command.side_effect = None
        with self.assertRaises(ValueError):
            self.send()
        self.assertEqual(self.command.call_count, 1)
        self.assertFalse(self.keys)

    def test_interrupt_after_paste_withholds_all_keys(self):
        self.inputs.side_effect = [{"state": "empty"}, {"state": "dialog"}]
        self.assertEqual(self.send()["delivery"], "unknown")
        self.assertFalse(self.keys)
        self.assertEqual(self.draft, self.text)
        self.assertEqual(self.command.call_count, 2)

    def test_no_submit_after_target_change_or_pending_decision(self):
        with (
            patch.object(self.inbox, "pending", return_value={("example", self.s.id)}),
            self.assertRaises(ValueError),
        ):
            self.send()
        self.command.assert_not_called()
        self.resolve.side_effect = [(self.s, self.root), (replace(self.s, pid=234), self.root)]
        self.assertEqual(self.send()["delivery"], "unknown")
        self.assertFalse(self.keys)

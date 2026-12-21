import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from ringback import sessions
from ringback.launch import COMMANDS, spawn

UID = "12345678-0000-4000-8000-0000abcdef12"
SURFACE = str(uuid4()).upper()
SENDER = str(uuid4()).upper()
INPUT = {
    "surface_id": SURFACE,
    "terminal": True,
    "agent": True,
    "state": "empty",
    "lifecycle": "running",
}


class AgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.enterContext(
            patch.dict(os.environ, {"HOME": str(self.home), "CMUX_SURFACE_ID": SENDER})
        )
        self.root = self.home / "project"
        self.root.mkdir()
        (self.root / ".git").mkdir()
        self.roots = {"project": self.root}
        self.row = {
            "agent": "codex",
            "cwd": str(self.root),
            "session_id": UID,
            "surface_id": SURFACE,
            "stored_pid_exists": True,
            "agent_lifecycle": "running",
            "active_for_surface": True,
        }
        self.session = sessions.Session(
            UID, "codex", "project", ".", "Tests", "Work", SURFACE, "working", "", None
        )

    def test_registry_joins_live_terminals_and_prefers_active_row(self):
        old = {
            **self.row,
            "active_for_surface": False,
            "session_id": str(uuid4()),
            "started_at": "2030",
        }
        dead = {**self.row, "surface_id": str(uuid4()), "stored_pid_exists": False}
        closed = {**self.row, "surface_id": str(uuid4())}
        tabs = [
            {"type": "terminal", "id": s["surface_id"], "title": "Tests"} for s in [self.row, dead]
        ]
        workspace = {"title": "Work", "panes": [{"surfaces": tabs}]}
        values = [
            {"sessions": [old, dead, closed, self.row]},
            {"windows": [{"workspaces": [workspace]}]},
        ]
        with patch("ringback.sessions.cmux", side_effect=values):
            self.assertEqual(sessions.sessions(self.roots), [self.session])

    def test_scope_and_exact_ids(self):
        forbidden = {**self.row, "cwd": str(self.home / "project-other")}
        allowed = {**self.row, "cwd": str(self.root / "src")}
        with patch("ringback.sessions.active_rows", return_value=[forbidden, allowed]):
            self.assertEqual(sessions.find_session(self.roots, "ABCDEF12").directory, "src")
            self.assertEqual(sessions.find_session(self.roots, UID).short, "abcdef12")
            for invalid in ["abcdef", "12345678", "Tests", SURFACE]:
                with self.assertRaises(ValueError):
                    sessions.find_session(self.roots, invalid)
            self.assertEqual(sessions.find_session(self.roots, SURFACE, allow_launch=True).uid, UID)
        with (
            patch("ringback.sessions.active_rows", return_value=[self.row, self.row]),
            self.assertRaises(ValueError),
        ):
            sessions.find_session(self.roots, "abcdef12")

    def test_legacy_names_and_busy_state(self):
        state_file = self.home / ".cache/agent-msg/agy" / f"{SURFACE}.json"
        state_file.parent.mkdir(parents=True)
        state_file.write_text('{"busy":false}')
        row = {**self.row, "agent": "antigravity"}
        with patch("ringback.sessions.active_rows", return_value=[row]):
            agy = sessions.find_session(self.roots, "12345678")
            self.assertEqual((agy.agent, agy.state), ("agy", "idle"))
        self.assertEqual(sessions.state({**row, "agent_lifecycle": "needsInput"}), "needs_input")

    def test_transcripts_yield_only_visible_replies(self):
        for agent, path, row in [
            (
                "claude",
                f".claude/projects/app/{UID}.jsonl",
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "answer"},
                            {"type": "tool_use", "text": "hidden"},
                        ],
                    },
                },
            ),
            (
                "codex",
                f".codex/sessions/date/rollout-{UID}.jsonl",
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "answer"}],
                    },
                },
            ),
            (
                "agy",
                f".gemini/antigravity-cli/brain/{UID}/logs/transcript_full.jsonl",
                {"type": "PLANNER_RESPONSE", "content": "answer"},
            ),
        ]:
            with self.subTest(agent=agent):
                transcript = self.home / path
                transcript.parent.mkdir(parents=True)
                transcript.write_text(
                    json.dumps(row) + '\n{"type":"user","content":"other"}\n{"partial"'
                )
                target = replace(self.session, transcript=transcript, agent=agent)
                self.assertEqual(
                    [r["text"] for r in sessions.recent_replies(target, 3)], ["answer"]
                )
                outside = self.home / f"{UID}.jsonl"
                transcript.rename(outside)
                transcript.symlink_to(outside)
                self.assertEqual(sessions.recent_replies(target, 3), [])

    def test_read_pending_prompt_and_protect_draft(self):
        with (
            patch("ringback.sessions.rpc", return_value={**INPUT, "waiting_on_human": True}),
            patch("ringback.sessions.run", return_value="Approve?") as cmd,
        ):
            result = sessions.inspect_session(self.session, 2, True)
            self.assertEqual(result["state"], "needs_input")
            self.assertEqual(result["screen"], "Approve?")
            cmd.assert_called_once_with("cmux", "read-screen", "--surface", SURFACE)
        with (
            patch("ringback.sessions.rpc", return_value={**INPUT, "state": "nonempty"}),
            patch("ringback.sessions.run", return_value="draft"),
            self.assertRaises(ValueError),
        ):
            sessions.inspect_session(self.session, 2, True)

    def test_message_uses_stdin_and_exact_session(self):
        payload = "one\n--help\n'$HOME'"
        with (
            patch("ringback.sessions.rpc", return_value=INPUT),
            patch(
                "ringback.sessions.run", return_value="sent ABCD1234 to codex abcdef12: queued"
            ) as cmd,
        ):
            receipt = sessions.message(self.session, payload)
            cmd.assert_called_once_with("agent-msg", UID, "-", stdin=payload)
            self.assertEqual(receipt["message_id"], "ABCD1234")
            self.assertEqual(receipt["delivery"], "queued")

    def test_replies_require_same_sender_recipient_and_thread(self):
        original = {
            "sender_surface_id": SENDER,
            "recipient_surface_id": SURFACE,
            "id": UID,
            "state": "read",
        }
        reply = {
            "sender_surface_id": SURFACE,
            "recipient_surface_id": SENDER,
            "created_at": "now",
            "in_reply_to": UID,
            "body": "fixed",
        }
        others = [{**reply, "in_reply_to": "other"}, {**reply, "sender_surface_id": "other"}]
        with patch(
            "ringback.sessions.cmux",
            side_effect=[{"messages": [original]}, {"messages": [*others, reply]}],
        ):
            result = sessions.delivery(self.session, "12345678")
            self.assertEqual(result["direct_replies"], [{"time": "now", "text": "fixed"}])
        with (
            patch(
                "ringback.sessions.cmux",
                return_value={"messages": [{**original, "sender_surface_id": "other"}]},
            ),
            self.assertRaises(ValueError),
        ):
            sessions.delivery(self.session, "12345678")

    def test_escape_only_during_active_turn(self):
        with patch("ringback.sessions.rpc") as rpc, patch("ringback.sessions.run") as cmd:
            for condition in [
                {"state": "nonempty"},
                {"waiting_on_human": True},
                {"lifecycle": "idle"},
                {"blocks_typing": True},
                {"surface_id": "different"},
                {"agent": False},
            ]:
                rpc.return_value = {**INPUT, **condition}
                with self.assertRaises(ValueError):
                    sessions.interrupt(self.session)
            cmd.assert_not_called()
            rpc.return_value = INPUT
            sessions.interrupt(self.session)
            cmd.assert_called_once_with("cmux", "send-key", "--surface", SURFACE, "escape")

    def test_agy_unknown_state_requires_a_recognized_empty_prompt(self):
        agy = replace(self.session, agent="agy")
        with (
            patch("ringback.sessions.rpc", return_value={**INPUT, "state": "unknown"}),
            patch("ringback.sessions.run") as cmd,
        ):
            cmd.return_value = "> unfinished"
            with self.assertRaises(ValueError):
                sessions.interrupt(agy)
            cmd.assert_called_once_with("cmux", "read-screen", "--surface", SURFACE)
            cmd.return_value = "> Auto mode: normal (shift+tab to cycle)"
            sessions.interrupt(agy)
            cmd.assert_called_with("cmux", "send-key", "--surface", SURFACE, "escape")

    def test_launch_uses_interactive_argv_and_keeps_task_out_of_shell(self):
        for agent in COMMANDS:
            with self.subTest(agent=agent):
                executable = self.home / agent
                executable.write_text('#!/bin/sh\nprintf "%s\\0" "$@"\n')
                executable.chmod(0o700)
                task = "--bad-option\n$(echo unsafe) 'quote' \"; echo wrong; #\nDo this!"
                with patch("ringback.launch.rpc", return_value={"surface_id": SURFACE}) as rpc:
                    launch = spawn(self.root, agent, task)
                params = rpc.call_args.kwargs
                self.assertEqual(launch["launch_id"], SURFACE)
                self.assertFalse(params["focus"])
                self.assertEqual(params["cwd"], str(self.root))
                command = params["initial_input"]
                self.assertNotIn("unsafe", command)
                prompt_file = Path(command.split("/bin/cat ")[1].split(")")[0].strip("'"))
                self.assertEqual(prompt_file.stat().st_mode & 0o777, 0o600)
                output = (
                    subprocess.check_output(
                        ["/bin/sh", "-c", command.rstrip("\r")],
                        cwd=self.root,
                        env={"PATH": str(self.home)},
                    )
                    .decode()
                    .split("\0")
                )
                self.assertEqual(output[:-2], ["--prompt-interactive"] if agent == "agy" else [])
                self.assertTrue(output[-2].endswith(task))
                self.assertFalse(prompt_file.exists())

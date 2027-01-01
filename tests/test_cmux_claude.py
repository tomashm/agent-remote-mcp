"""Synthetic cmux surfaces. No live terminal or user input."""

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agent_remote_mcp import cmux, composer, recovery, sessions
from agent_remote_mcp.backend import Live, Terminal


def grid(body="", *, hint=False):
    width = 64
    rule = "─" * width
    marker = "❯\xa0"
    cells = [
        {"row": 0, "text": rule, "column": 0, "cell_width": width},
        {"row": 1, "text": marker, "column": 0, "cell_width": 2, "style_id": 0},
        {"row": 2, "text": rule, "column": 0, "cell_width": width},
    ]
    if hint:
        cells.insert(
            2, {"row": 1, "text": body, "column": 2, "cell_width": len(body), "style_id": 1}
        )
    else:
        cells[1].update(text=marker + body, cell_width=2 + len(body))
    return {
        "anchor": "screen",
        "full": True,
        "rows": 3,
        "columns": width,
        "cursor": {"visible": True, "row": 1, "column": 2 if hint else 2 + len(body)},
        "styles": [{"id": 0, "faint": False}, {"id": 1, "faint": True}],
        "row_spans": cells,
    }


class ClaudeTerminal(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        self.surface = str(uuid4()).upper()
        self.workspace = str(uuid4())
        self.tab = Terminal(
            "cmux", self.surface, "Demo", True, launch_cwd=self.root, workspace_id=self.workspace
        )
        self.session = Live(
            "claude", str(uuid4()), self.root, "Review", "idle", pid=42, terminal=self.tab
        )
        self.info: dict = {"agent": True, "state": "empty", "workspace_id": self.workspace.upper()}
        self.frame: dict = grid("Try another step", hint=True)
        self.pane = {"id": self.surface.lower(), "top_level_pids": [42], "cmux_process_pids": [42]}
        self.surfaces = [self.pane]
        workspace = {"id": self.workspace.upper(), "panes": [{"surfaces": self.surfaces}]}
        tree = {"windows": [{"workspaces": [workspace]}]}
        self.commands = []
        self.receipt = {"state": "queued"}
        self.process = f"42 41 41 41 {os.getuid()} S+ ttys007 /bin/claude"
        self.enterContext(patch.object(cmux, "cmux", return_value=tree))
        self.enterContext(patch.object(cmux, "input_state", return_value=self.info))
        self.enterContext(patch.object(cmux, "discover", return_value=[self.session]))
        self.enterContext(patch.object(cmux, "outgoing", return_value=self.receipt))
        self.enterContext(patch.object(cmux.time, "sleep"))
        self.enterContext(patch.object(composer, "frame", side_effect=lambda *_: self.frame))
        self.enterContext(patch.object(cmux, "run", side_effect=self.run_command))

    def run_command(self, *args):
        if args[0] == "ps":
            return self.process if "-ww" in args else "/usr/bin/login"
        self.assertEqual(args[:1], ("cmux",))
        self.assertEqual(args[2:4], ("--surface", self.surface))
        if args[1] == "read-screen":
            return "\n".join(
                "".join(s["text"] for s in self.frame["row_spans"] if s["row"] == i)
                for i in range(3)
            )
        self.commands.append(args[-1])
        if args[1] == "send":
            self.assertEqual(args[4:], ("--paste", "--", cmux.NUDGE))
            self.info.update(state="draft", draft_length=len(cmux.NUDGE))
            self.frame = grid(cmux.NUDGE)
            self.after_paste()
        elif args[-1] == "enter":
            self.info.update(state="empty")
            self.frame = grid()
            self.receipt.update(state="read")
        elif args[-1] == "ctrl+u":
            self.info.update(state="empty")
            self.frame = grid()
        else:
            self.fail(args)
        return "OK"

    def after_paste(self):
        pass

    def test_missing_tty_and_suggestion_allow_only_a_verified_nudge(self):
        self.assertIsNone(cmux.wake_blocker(self.session))
        report, screen = recovery.inspect(self.session, reveal=True)
        self.assertEqual(report["observed_state"], "idle")
        self.assertTrue(screen)
        self.assertNotIn("Try another step", screen or "")
        receipt = cmux.confirm(self.session, str(uuid4()))
        self.assertEqual(receipt["delivery"], "read")
        self.assertEqual(self.commands, [cmux.NUDGE, "enter"])

    def test_no_tty_needs_unique_surface_and_matching_process(self):
        good = self.process
        for bad in (
            good.replace("41 41 41", "41 41 43"),
            good.replace("ttys007", "??"),
            good.replace("S+", "T"),
            good.replace("claude", "sh"),
            good.replace(f" {os.getuid()} S+", f" {os.getuid() + 1} S+"),
        ):
            self.process = bad
            self.assertFalse(cmux.foreground(self.session))
        self.process = good
        for change in ({"top_level_pids": []}, {"cmux_process_pids": []}, {"id": str(uuid4())}):
            with patch.dict(self.pane, change):
                self.assertFalse(cmux.foreground(self.session))
        self.surfaces.append(dict(self.pane))
        self.assertFalse(cmux.foreground(self.session))
        self.assertTrue(cmux.wake_blocker(self.session))
        self.assertEqual(self.commands, [])

    def test_ambiguous_or_real_text_is_neither_revealed_nor_submitted(self):
        draft = grid("Try another step")
        draft["cursor"]["column"] = 2
        partial = grid("Try another step", hint=True)
        partial["row_spans"][2]["column"] = 3
        mixed = grid("Try", hint=True)
        mixed["row_spans"].insert(
            3, {"row": 1, "text": " draft", "column": 5, "style_id": 0, "cell_width": 6}
        )
        for f in (draft, partial, mixed, grid("draft"), {**grid("test", hint=True), "full": False}):
            self.frame = f
            self.assertIsNone(recovery.inspect(self.session, reveal=True)[1])
            self.assertIn("Cannot verify", cmux.wake(self.session, "message"))
        self.frame = grid("Try another step", hint=True)
        self.info.update(state="draft", blocks_typing=True)
        self.assertIn("draft", cmux.wake(self.session, "message"))
        self.info.update(state="dialog")
        with self.assertRaises(ValueError):
            cmux.wake(self.session, "message")
        self.assertEqual(self.commands, [])

    def test_changed_text_or_workspace_prevents_enter_and_cleanup(self):
        for change in (
            lambda: setattr(self, "frame", grid(cmux.NUDGE + " more")),
            lambda: self.info.update(workspace_id=str(uuid4())),
        ):
            self.frame = grid()
            self.info.update(state="empty")
            with patch.object(self, "after_paste", side_effect=change):
                self.assertIn("withheld", cmux.wake(self.session, "message"))
        self.assertEqual(self.commands, [cmux.NUDGE, cmux.NUDGE])

    def test_pickup_while_pasting_clears_only_the_intact_nudge(self):
        with patch.object(
            self, "after_paste", side_effect=lambda: self.receipt.update(state="read")
        ):
            self.assertEqual(cmux.confirm(self.session, "message")["delivery"], "read")
        self.assertEqual(self.commands, [cmux.NUDGE, "ctrl+u"])

    def test_directory_change_while_busy_preserves_the_verified_launch(self):
        native = replace(self.session, terminal=None, state="working")
        moved = replace(self.session, cwd=self.root / "other", state="working")
        hub = sessions.Sessions({self.root.name: self.root}, "cmux")
        with (
            patch.object(sessions, "claude_sessions", return_value=[native]),
            patch.object(sessions.codex, "discover", return_value=[]),
            patch.object(sessions.hooks, "discover", return_value=[]),
            patch.object(cmux, "discover", return_value=[moved]),
            patch.object(sessions.transcripts, "claude_logs", return_value={}),
            patch.object(sessions, "recent", return_value=[]),
        ):
            (row,), warnings = hub.list_sessions(False)
            self.assertEqual(warnings, [])
            self.assertEqual(row["project"], self.root.name)
            self.assertEqual(hub.read(native.id, 1, False, None)["state"], "working")
            self.pane["top_level_pids"] = []
            self.assertIsNone(sessions.merge_reports([native, moved], hub.roots))
            marker = cmux.workspace_marker(self.workspace)
            assert marker
            marker.parent.mkdir(parents=True)
            marker.touch()
            (row,), warnings = hub.list_sessions(False)
            self.assertEqual(warnings, [])
            self.assertEqual(row["project"], self.root.name)
            self.assertFalse(row["has_screen"] or row["can_send"] or row["can_interrupt"])
            self.assertEqual(hub.read(native.id, 1, False, None)["state"], "working")
            with self.assertRaises(ValueError):
                hub.send(native.id, "continue")
            self.assertIsNone(sessions.merge_reports([replace(native, pid=43), moved], hub.roots))
            self.assertEqual(
                sessions.discover("cmux", {"elsewhere": self.root / "elsewhere"}), ([], [])
            )

    def test_failure_logs_explain_blockers_without_recording_input(self):
        self.info.update(state="draft", blocks_typing=True)
        self.frame = grid("private words")
        with (
            self.assertLogs("agent_remote_mcp.local", level="WARNING") as logs,
            patch("agent_remote_mcp.local.time.monotonic", return_value=42),
        ):
            for _ in range(2):
                cmux.confirm(self.session, "message")
                recovery.apply(self.session, {}, reveal=True)
            with patch.object(cmux, "outgoing", side_effect=ValueError("private words")):
                cmux.confirm(self.session, "message")
        self.assertEqual(len(logs.output), 3)
        for action in ("screen", "delivery", "wake"):
            self.assertTrue(any(action in line for line in logs.output))
        self.assertNotIn("private words", str(logs.output))
        self.assertNotIn(self.session.uid, str(logs.output))

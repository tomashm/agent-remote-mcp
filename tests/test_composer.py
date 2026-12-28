import os
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_remote_mcp import cmux, composer
from agent_remote_mcp.backend import Live, Terminal

WORKSPACE = "abcdabcd-2000-4000-8000-000000000000"
HINT = "Ask Codex to do anything"
WAKE = "Check your cmux inbox."


def frame(text=HINT, faint=True, left=14):
    spans = []

    def add(y, x, value, style=1):
        spans.append(
            {"row": y, "column": x, "cell_width": len(value), "text": value, "style_id": style}
        )

    for y in range(5):
        if left:
            add(y, 0, "› Session" if y == 1 else "Sidebar", 0)
            add(y, left - 2, "│", 0)
    add(0, left, " " * 60)
    add(1, left, "›")
    add(1, left + 1, " ")
    add(1, left + 2, text, 2 if faint else 1)
    add(1, left + 2 + len(text), " " * (58 - len(text)))
    add(2, left, " " * 60)
    add(3, left, "Status", 0)
    add(4, left, "? for shortcuts", 0)
    return {
        "anchor": "screen",
        "full": True,
        "active_screen": "alternate",
        "surface_id": "pane",
        "columns": left + 60,
        "rows": 5,
        "row_spans": spans,
        "styles": [
            {"id": i, "background": "prompt" if i else "base", "faint": i == 2} for i in range(3)
        ],
        "cursor": {"visible": True, "row": 1, "column": left + 2 + (0 if faint else len(text))},
    }


class ComposerTests(unittest.TestCase):
    def test_sidebar_and_placeholder_are_distinct_from_real_draft(self):
        for left in (0, 14, 38):
            self.assertEqual(composer.content(frame(left=left)), "")
            self.assertEqual(composer.content(frame(HINT, False, left)), HINT)
            self.assertEqual(composer.content(frame(WAKE, False, left)), WAKE)
            self.assertIsNone(composer.content(frame("other", True, left)))
        actual = frame(HINT, False)
        actual["cursor"]["column"] = 16
        self.assertIsNone(composer.content(actual))

    def test_fail_closed_on_menu_continuation_focus_and_stale_frames(self):
        for change in [{"anchor": "viewport"}, {"full": False}, {"active_screen": "primary"}]:
            self.assertIsNone(composer.content(frame() | change))
        for change in [{"visible": False}, {"column": 4}, {"row": 3}]:
            case = frame()
            case["cursor"].update(change)
            self.assertIsNone(composer.content(case))
        for row, value in ((2, "continuation"), (3, "Esc to cancel"), (4, "Enter to select")):
            case = frame()
            next(s for s in case["row_spans"] if s["row"] == row and s["column"] == 14)["text"] = (
                value
            )
            self.assertIsNone(composer.content(case))
        with patch.object(
            composer,
            "rpc",
            return_value={"surface_id": "other", "workspace_id": WORKSPACE, "render_grid": frame()},
        ):
            self.assertIsNone(composer.read("pane", WORKSPACE))


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        self.session = Live(
            "codex",
            "test",
            Path.cwd(),
            "example",
            "idle",
            pid=13,
            terminal=Terminal("cmux", "pane", "project", True, tty="tty01", workspace_id=WORKSPACE),
        )
        self.raw: dict = {
            "agent": True,
            "terminal": True,
            "surface_id": "pane",
            "workspace_id": WORKSPACE.upper(),
            "lifecycle": "idle",
            "state": "draft",
            "blocks_typing": True,
            "draft_length": 85,
        }
        self.live = self.enterContext(patch.object(cmux, "discover", return_value=[self.session]))
        self.enterContext(patch.object(cmux, "rpc", return_value=self.raw))
        self.enterContext(patch.object(cmux, "foreground_pid", return_value=13))
        self.enterContext(patch.object(cmux.time, "sleep"))
        self.invoke = self.enterContext(patch.object(cmux, "run"))
        self.content_original = composer.read
        self.content = self.enterContext(patch.object(composer, "read", return_value=""))
        self.info = cmux.input_state(self.session)

    def test_resumed_codex_can_only_receive_a_verified_inbox_nudge(self):
        session = replace(self.session, state="unknown")
        self.live.return_value = [session]
        self.raw.update(agent=False, state="empty", lifecycle="unknown", blocks_typing=False)
        self.invoke.return_value = "Command Center │ › " + HINT
        self.assertIsNone(cmux.wake_blocker(session))
        with self.assertRaises(ValueError):
            cmux.submit_codex(session, self.raw, "original task", "ticket")
        with patch.object(cmux, "outgoing", return_value={"state": "queued"}):
            self.content.side_effect = ["", WAKE, ""]
            self.assertIn("Wake-up sent", cmux.wake(session, "ticket"))
        self.assertEqual(
            [c.args[-1] for c in self.invoke.call_args_list if c.args[1].startswith("send")],
            [WAKE, "enter"],
        )

    def test_untracked_codex_requires_identity_idle_grid_and_a_queued_message(self):
        session = replace(self.session, state="unknown")
        self.live.return_value = [session]
        self.raw.update(agent=False, state="empty", lifecycle="unknown", blocks_typing=False)
        for view in ("› " + HINT + "\nEsc to interrupt", "Enter to select · Esc to cancel", ""):
            self.invoke.return_value = view
            self.assertIsNotNone(cmux.wake_blocker(session))
        self.invoke.return_value = "› " + HINT
        with patch.object(cmux, "foreground_pid", return_value=14):
            self.assertIsNotNone(cmux.wake_blocker(session))
        with patch.dict(self.raw, state="menu"):
            self.assertIsNotNone(cmux.wake_blocker(session))
        self.content.return_value = "draft"
        self.assertIsNotNone(cmux.wake_blocker(session))
        self.content.return_value = ""
        with patch.object(cmux, "outgoing", return_value={"state": "read"}):
            self.assertFalse(cmux.wake(session, "ticket"))
        self.assertFalse(any(c.args[1].startswith("send") for c in self.invoke.call_args_list))

    def test_discovered_id_matches_uppercase_input_and_mixed_replay(self):
        result = {"surface_id": "pane", "workspace_id": WORKSPACE, "render_grid": frame()}
        with patch.object(composer, "rpc", return_value=result):
            self.assertEqual(self.content_original("pane", WORKSPACE.upper()), "")
            result["workspace_id"] = "00000000-2000-4000-8000-000000000000"
            self.assertIsNone(self.content_original("pane", WORKSPACE))
        self.raw["workspace_id"] = WORKSPACE
        self.content.side_effect = ["", WAKE, ""]
        self.assertTrue(cmux.submit_codex(self.session, self.info, WAKE))
        self.invoke.assert_called_with("cmux", "send-key", "--surface", "pane", "enter")

    def test_different_or_invalid_workspace_never_receives_input(self):
        for changed in ("00000000-2000-4000-8000-000000000000", None, "invalid"):
            with self.assertRaises(ValueError):
                cmux.submit_codex(self.session, {**self.info, "workspace_id": changed}, WAKE)
            self.raw["workspace_id"] = changed
            with self.assertRaises(ValueError):
                cmux.submit_codex(self.session, self.info, WAKE)
        self.invoke.assert_not_called()

    def test_only_override_when_revalidated_and_submit_once(self):
        self.assertEqual(self.info["state"], "empty")
        self.content.side_effect = ["", WAKE, ""]
        self.assertTrue(cmux.submit_codex(self.session, self.info, WAKE))
        self.assertEqual(self.invoke.call_count, 2)
        self.assertIn("--force", self.invoke.call_args_list[0].args)
        self.assertEqual(self.invoke.call_args_list[1].args[-1], "enter")
        self.invoke.reset_mock()
        for changed in (None, "draft", HINT):
            self.content.side_effect = [changed]
            with self.assertRaises(ValueError):
                cmux.submit_codex(self.session, self.info, WAKE)
        self.invoke.assert_not_called()

    def test_late_pickup_and_lost_enter_clear_only_our_exact_line(self):
        working = replace(self.session, state="working")
        self.live.side_effect = [[self.session], [working], [working]]
        with patch.object(
            cmux,
            "outgoing",
            side_effect=[{"state": "queued"}, {"state": "read"}, {"state": "read"}],
        ):
            self.content.side_effect = ["", WAKE, ""]
            self.assertFalse(cmux.submit_codex(self.session, self.info, WAKE, "message"))
        self.assertEqual([c.args[-1] for c in self.invoke.call_args_list], [WAKE, "ctrl+u"])
        self.invoke.reset_mock()
        self.live.side_effect = None
        self.content.side_effect = ["", WAKE, WAKE, ""]
        with self.assertRaisesRegex(ValueError, "cleared"):
            cmux.submit_codex(self.session, self.info, WAKE)
        self.assertEqual(
            [c.args[-1] for c in self.invoke.call_args_list], [WAKE, "enter", "ctrl+u"]
        )

    def test_never_clear_or_submit_foreign_text_or_a_replaced_session(self):
        for changed in (WAKE + " edited", WAKE[:8], None):
            self.content.side_effect = ["", changed, changed]
            with self.assertRaises(ValueError):
                cmux.submit_codex(self.session, self.info, WAKE)
            self.assertEqual(self.invoke.call_count, 1)
            self.invoke.reset_mock()
        self.live.return_value = [replace(self.session, pid=14)]
        with self.assertRaises(ValueError):
            cmux.submit_codex(self.session, self.info, WAKE)
        self.invoke.assert_not_called()

    def test_login_child_requires_registered_foreground_process(self):
        tab = Terminal("cmux", "pane", "project", True, workspace_id=WORKSPACE)
        session = replace(self.session, terminal=tab)
        row = f"13 11 11 11 {os.getuid()} S+ tty01 /bin/codex"
        for process, parent, expected in (
            (row, "/usr/bin/login", True),
            (row, "/bin/sh", False),
            (row.replace("11 11 11", "11 11 12"), "/usr/bin/login", False),
            (row.replace("codex", "sh"), "/usr/bin/login", False),
        ):
            self.invoke.side_effect = [process, parent]
            self.assertEqual(cmux.foreground(session), expected)

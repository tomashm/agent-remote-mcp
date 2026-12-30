import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agent_remote_mcp import herdr, hooks
from agent_remote_mcp.backend import Live, Terminal
from agent_remote_mcp.cli import live_projects
from agent_remote_mcp.sessions import Sessions, claude_sessions, discover


class ExistingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "projects/sample"
        (self.root / ".git").mkdir(parents=True)
        self.env = {"HOME": str(self.home), "PATH": str(self.home)}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.uid = str(uuid4())
        self.roots = {"sample": self.root}
        self.native = Live("claude", self.uid, self.root, "review", "idle", pid=33)
        self.term = Terminal("cmux", str(uuid4()), "work", True)
        self.herdr = {
            "agent": "claude",
            "terminal_id": "term_abc",
            "agent_status": "idle",
            "pane_id": "w2:p1",
            "workspace_id": "w2",
            "cwd": str(self.root),
            "interactive_ready": True,
            "name": "review",
        }

    def test_default_does_not_probe_terminals_even_inside_a_mux(self):
        with (
            patch.dict(os.environ, {"CMUX_SURFACE_ID": "x", "HERDR_ENV": "1"}),
            patch("agent_remote_mcp.cmux.discover") as cmux,
            patch("agent_remote_mcp.herdr.discover") as herdr_list,
        ):
            self.assertEqual(discover(None), ([], []))
            cmux.assert_not_called()
            herdr_list.assert_not_called()

    def test_native_claude_is_readable_without_forking_a_live_process(self):
        raw = [
            {
                "sessionId": self.uid,
                "name": "review",
                "cwd": str(self.root),
                "status": "waiting",
                "startedAt": 100000,
                "pid": 55,
            }
        ]
        log = self.home / ".claude/projects/some-path" / f"{self.uid}.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Need a decision"}],
                    },
                }
            )
        )
        hub = Sessions(self.roots)
        with (
            patch("agent_remote_mcp.sessions.shutil.which", return_value="/fixture/claude"),
            patch("agent_remote_mcp.sessions.run", return_value=json.dumps(raw)) as invoke,
        ):
            (row,) = claude_sessions()
            invoke.assert_called_once_with("claude", "agents", "--json")
            self.assertEqual(row.state, "needs_input")
            rows, warnings = hub.list_sessions(True)
            self.assertEqual(warnings, [])
            self.assertFalse(rows[0]["can_send"])
            self.assertEqual(rows[0]["latest"]["text"], "Need a decision")
            self.assertEqual(
                hub.read(row.id, 1, False, None)["replies"][0]["text"], "Need a decision"
            )
            with self.assertRaises(ValueError):
                hub.send(row.id, "hello")
            with self.assertRaises(ValueError):
                hub.interrupt(row.id)

    def test_exact_id_merge_and_no_retry_after_native_error(self):
        native = replace(self.native, agent="codex", loaded=True, state="working")
        term = replace(native, terminal=self.term, loaded=False)
        hub = Sessions(self.roots, "cmux")
        with (
            patch("agent_remote_mcp.codex.discover", return_value=[native]),
            patch("agent_remote_mcp.cmux.discover", return_value=[term]) as cmux,
            patch("agent_remote_mcp.cmux.input_state", return_value={"agent": True}),
            patch(
                "agent_remote_mcp.codex.message", side_effect=ValueError("unconfirmed")
            ) as native_send,
            patch("agent_remote_mcp.cmux.message") as fallback,
            patch(
                "agent_remote_mcp.codex.interrupt", return_value={"interrupt_requested": True}
            ) as stop,
        ):
            rows, _ = hub.list_sessions(False)
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["has_screen"])
            with patch("agent_remote_mcp.cmux.screen", return_value="Esc to interrupt") as screen:
                receipt = hub.send(native.id, "hello")
            screen.assert_called_once()
            self.assertEqual(receipt["delivery"], "unknown")
            self.assertEqual(receipt["recovery"]["observed_state"], "working")
            self.assertIn("unconfirmed", receipt["delivery_note"])
            native_send.assert_called_once()
            fallback.assert_not_called()
            hub.interrupt(native.id)
            stop.assert_called_once()
            cmux.return_value = [replace(term, cwd=self.home)]
            self.assertEqual(hub.list_sessions(False)[0], [])
            with self.assertRaises(ValueError):
                hub.send(native.id, "wrong project")

    def test_slash_commands_require_one_printable_line_and_an_idle_terminal(self):
        hub = Sessions(self.roots, "cmux")
        session = replace(self.native, agent="codex", loaded=True, terminal=self.term)
        with (
            patch.object(hub.direct, "owns", return_value=False) as owns,
            patch.object(hub.direct, "send") as direct,
            patch.object(hub, "resolve") as resolve,
            patch("agent_remote_mcp.codex.message") as queue,
            patch("agent_remote_mcp.cmux.slash_command") as submit,
        ):
            for change in (
                {"state": "working"},
                {"state": "needs_input"},
                {"state": "unknown"},
                {"terminal": None},
                {"terminal": replace(self.term, own=True)},
                {"terminal": replace(self.term, can_prompt=False)},
            ):
                resolve.return_value = (replace(session, **change), self.root)
                with self.assertRaises(ValueError):
                    hub.send(session.id, "/status")
            resolve.return_value = (session, self.root)
            for text in ("/rename a\n/status", "/rename\tb", "/rename \x1b", "/test\u2028x"):
                with self.assertRaisesRegex(ValueError, "single line"):
                    hub.send(session.id, text)
            owns.return_value = True
            with self.assertRaises(ValueError):
                hub.send("launch", "/status")
            direct.assert_not_called()
            queue.assert_not_called()
            owns.return_value = False
            hub.send(session.id, "/src/main.py needs review")
            queue.assert_called_once_with(session, "/src/main.py needs review")
            submit.assert_not_called()

    def test_herdr_slash_commands_use_an_empty_prompt_on_the_same_pane(self):
        hub = Sessions(self.roots, "herdr")
        terminal = Terminal("herdr", "w2:p1", "w2", True)
        for agent, prompt in [
            ("claude", "❯\u00a0"),
            ("codex", "› \x1b[2mSuggestion\x1b[0m\r\n"),
            ("agy", "> "),
        ]:
            session = replace(self.native, agent=agent, terminal=terminal)
            with (
                self.subTest(agent=agent),
                patch.object(hub, "resolve", return_value=(session, self.root)),
                patch.object(herdr, "discover", return_value=[session]) as live,
                patch.object(herdr, "run", return_value=prompt) as read,
                patch.object(herdr, "command") as invoke,
            ):
                hub.send(session.id, "/rename Demo")
                invoke.assert_called_once_with("agent", "prompt", "w2:p1", "/rename Demo")
                invoke.reset_mock()
                for other in [
                    replace(session, state="working"),
                    replace(session, pid=55, uid="other"),
                ]:
                    live.return_value = [other]
                    with self.assertRaises(ValueError):
                        hub.send(session.id, "/rename Demo")
                live.return_value = [session]
                for viewport in [
                    "",
                    "❯ draft",
                    "› draft",
                    "> draft",
                    prompt.rstrip() + "\n  draft",
                ]:
                    read.return_value = viewport
                    with self.assertRaises(ValueError):
                        hub.send(session.id, "/rename Demo")
                invoke.assert_not_called()

    def test_herdr_matches_exact_foreground_pid_and_refreshes_before_send(self):
        hub = Sessions(self.roots, "herdr")
        row = self.herdr

        def command(*args):
            if args == ("agent", "list"):
                return {"agents": [row]}
            if args == ("pane", "process-info", "--pane", "w2:p1"):
                return {"process_info": {"foreground_process_group_id": 33}}
            return {}

        with (
            patch("agent_remote_mcp.sessions.claude_sessions", return_value=[self.native]),
            patch("agent_remote_mcp.herdr.command", side_effect=command) as call,
            patch("agent_remote_mcp.herdr.run", return_value="working") as read,
        ):
            rows, _ = hub.list_sessions(True)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["latest"]["source"], "terminal")
            self.assertEqual(rows[0]["id"], self.native.id)
            self.assertTrue(hub.read(self.native.id, 1, True, None)["screen"])
            self.assertIn("visible", read.call_args.args)
            read.return_value = "❯ unfinished input"
            detail = hub.read(self.native.id, 1, True, None)
            self.assertFalse(detail["replies"])
            self.assertIsNone(detail["screen"])
            self.assertEqual(detail["recovery"]["needs_user"], "possible draft")
            with self.assertRaisesRegex(ValueError, "Not delivered"):
                hub.send(self.native.id, "wait")
            self.assertFalse(any(c.args[:2] == ("agent", "prompt") for c in call.call_args_list))
            read.return_value = "❯ "
            hub.send(self.native.id, "--hello")
            call.assert_called_with(
                "agent",
                "prompt",
                "w2:p1",
                " --hello",
                "--wait",
                "--until",
                "working",
                "--until",
                "blocked",
                "--timeout",
                "5500",
            )
            row["agent_status"] = "blocked"
            with self.assertRaises(ValueError):
                hub.send(self.native.id, "cannot approve")
            row["cwd"] = str(self.home)
            self.assertFalse(hub.resolve(self.native.id)[0].can_send)

    def test_native_duplicates_and_terminal_subdirectories_respect_project_boundaries(self):
        subdir = self.root / "docs"
        subdir.mkdir()
        terminal = replace(self.native, cwd=subdir, terminal=self.term, state="needs_input")
        hub = Sessions(self.roots, "cmux")
        with (
            patch("agent_remote_mcp.sessions.claude_sessions", return_value=[self.native] * 2),
            patch("agent_remote_mcp.cmux.discover", return_value=[terminal]),
        ):
            self.assertEqual(discover(None), ([self.native], []))
            self.assertEqual(live_projects("cmux"), [self.root])
            merged, root = hub.resolve(self.native.id)
            self.assertEqual(root, self.root)
            self.assertEqual(merged.state, "needs_input")
            self.assertFalse(merged.can_send)
            (subdir / ".git").mkdir()
            hub.roots[subdir.name] = subdir
            rows, warnings = hub.list_sessions(False)
            self.assertFalse(rows)
            self.assertIn("conflicting projects", warnings[0])
            with self.assertRaises(ValueError):
                hub.read(self.native.id, 1, True, None)

    def test_herdr_launch_follows_first_prompt_to_the_registered_session(self):
        hub = Sessions(self.roots, "herdr")
        hub.direct.spawn_args = {"codex": ("--model", "example")}
        pane = self.herdr
        task = "--help\n$(ignored)"
        started = {**pane, "agent": "codex", "name": "codex-abc"}
        running = {
            **started,
            "agent_status": "working",
            "agent_session": {"agent": "codex", "kind": "id", "value": self.uid},
        }
        with (
            patch.object(herdr, "token_hex", return_value="abc"),
            patch.object(herdr.time, "sleep"),
            patch.object(herdr, "command") as invoke,
            patch.object(herdr, "run", return_value="progress") as screen,
        ):
            invoke.side_effect = [
                {"workspaces": []},
                {"root_pane": pane},
                {"agent": started},
                {"agent": started},
                {"agent": started | {"name": None}},
                {"agent": started | {"name": None}},
                {"agent": running},
                {"snapshot": {"agents": [running]}},
            ]
            launch = hub.spawn("sample", "codex", task)
            calls = [c.args for c in invoke.call_args_list]
            self.assertIn("--no-focus", calls[1])
            self.assertIn(str(self.root), calls[1])
            self.assertEqual(
                calls[2][:7], ("agent", "start", "codex-abc", "--kind", "codex", "--pane", "w2:p1")
            )
            self.assertEqual(calls[2][-3:], ("--", "--model", "example"))
            self.assertEqual(calls[4], ("agent", "rename", "w2:p1", "--clear"))
            self.assertNotIn("--label", calls[1])
            self.assertEqual(calls[5], ("agent", "prompt", "w2:p1", " " + task))
            self.assertEqual(calls[6], ("agent", "get", "w2:p1"))
            sid = launch["launch_id"]
            self.assertEqual(sid, f"codex/{self.uid}")
            self.assertTrue(launch["has_screen"] and launch["can_send"])
            self.assertEqual(launch["state"], "working")
            invoke.side_effect = None
            invoke.return_value = {"agents": [running]}
            (listed,), _ = hub.list_sessions(False)
            self.assertEqual(listed["id"], sid)
            self.assertEqual(hub.read(sid, 2, True, None)["screen"], "progress")
            self.assertTrue(all("visible" in c.args for c in screen.call_args_list))
            screen.return_value = "› "
            hub.send(sid, "continue")
            invoke.assert_called_with("agent", "prompt", "w2:p1", "continue")
            self.assertFalse(hub.direct.jobs)

    def test_herdr_checks_activity_without_retrying_a_stalled_submission(self):
        session = replace(self.native, terminal=Terminal("herdr", "pane", "work", True))
        with (
            patch.object(herdr, "discover", return_value=[session]),
            patch.object(herdr, "run", return_value="❯ "),
            patch.object(herdr, "command") as call,
        ):
            call.return_value = {"agent": {"pane_id": "pane", "agent_status": "working"}}
            result = herdr.message(session, "hello")
            self.assertIn("observed new activity", result["delivery_note"])
            self.assertIn("--wait", call.call_args.args)
            call.reset_mock()
            call.side_effect = ValueError("timeout")
            with self.assertRaisesRegex(ValueError, "Delivery unconfirmed"):
                herdr.message(session, "another")
            self.assertEqual(call.call_count, 1)

    def test_herdr_only_falls_back_before_workspace_creation(self):
        hub = Sessions(self.roots, "herdr")
        with (
            patch.object(herdr, "command") as invoke,
            patch.object(hub.direct, "spawn") as direct,
            patch.object(herdr, "token_hex", return_value="abc"),
        ):
            invoke.side_effect = ValueError("offline")
            hub.spawn("sample", "claude", "test")
            direct.assert_called_once_with(self.root, "claude", "test")
            direct.reset_mock()
            started = {**self.herdr, "name": "claude-abc"}
            invoke.side_effect = [
                {"workspaces": []},
                {"root_pane": self.herdr},
                ValueError("startup blocked"),
                {
                    "agent": {
                        k: v
                        for k, v in (started | {"agent_status": "blocked"}).items()
                        if k != "name"
                    }
                },
            ]
            with patch.object(herdr, "run", return_value="Please sign in to continue"):
                result = hub.spawn("sample", "claude", "test")
            self.assertEqual(result["waiting_for"], "sign-in")
            self.assertEqual(result["task_status"], "not_submitted")
            invoke.assert_called_with("agent", "get", self.herdr["pane_id"])
            for change in [{"agent_status": "blocked"}, {"interactive_ready": False}]:
                invoke.side_effect = [
                    {"workspaces": []},
                    {"root_pane": self.herdr},
                    {"agent": started | change},
                    {"agent": started | change | {"name": None}},
                ]
                with patch.object(herdr, "run", return_value="Choose your theme"):
                    result = hub.spawn("sample", "claude", "test")
                self.assertEqual(result["startup"], "agent_started")
                self.assertEqual(result["waiting_for"], "theme selection")
                self.assertEqual(result["task_status"], "not_submitted")
            for change in [
                {"terminal_id": "term_other"},
                {"cwd": str(self.home)},
                {"agent": "codex"},
                {"pane_id": "w3:p1"},
            ]:
                invoke.reset_mock()
                invoke.side_effect = [
                    {"workspaces": []},
                    {"root_pane": self.herdr},
                    {"agent": started | change},
                ]
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "retrying"):
                    hub.spawn("sample", "claude", "test")
                self.assertEqual(invoke.call_count, 3)
            invoke.side_effect = [
                {"workspaces": []},
                {"root_pane": self.herdr},
                {"agent": started},
                {"agent": started},
                {"agent": started | {"name": None}},
                ValueError("lost receipt"),
            ]
            result = hub.spawn("sample", "claude", "test")
            self.assertEqual(result["task_status"], "unconfirmed")
            self.assertIsNone(result["launch_id"])
            direct.assert_not_called()

    def test_herdr_rejects_blocked_unready_or_own_terminal(self):
        for status in ["working", "blocked", "unknown", "done", "idle"]:
            row = {
                **self.herdr,
                "agent": "antigravity",
                "agent_session_id": self.uid,
                "agent_status": status,
            }
            with patch("agent_remote_mcp.herdr.command", return_value={"agents": [row]}) as call:
                (session,) = herdr.discover()
                self.assertEqual(session.agent, "agy")
                self.assertEqual(session.can_send, status in ("working", "done", "idle"))
                if status == "working":
                    herdr.interrupt(session)
                    call.assert_called_with("agent", "send-keys", "w2:p1", "esc")
                else:
                    with self.assertRaises(ValueError):
                        herdr.interrupt(session)
                row["interactive_ready"] = False
                self.assertFalse(herdr.discover()[0].can_send)
                with patch.dict(os.environ, {"HERDR_PANE_ID": row["pane_id"]}):
                    own = herdr.discover()[0]
                    self.assertFalse(own.can_interrupt or own.can_send)

    def test_offline_adapter_leaves_native_sessions_available(self):
        with (
            patch("agent_remote_mcp.sessions.claude_sessions", return_value=[self.native]),
            patch("agent_remote_mcp.herdr.discover", side_effect=ValueError("private info")),
        ):
            sessions, warnings = discover("herdr")
            self.assertEqual(sessions, [self.native])
            self.assertIn("Herdr", warnings[0])
            self.assertNotIn("private", warnings[0])

    def test_live_roots_use_innermost_repo_and_ignore_outside_projects(self):
        rows = [
            replace(self.native, cwd=self.root / ".git"),
            replace(self.native, uid=str(uuid4()), cwd=self.home),
        ]
        with patch("agent_remote_mcp.cli.discover", return_value=(rows, [])):
            self.assertEqual(live_projects(None), [self.root])

    def test_passive_hooks_expire_and_never_store_prompt_text_or_grant_control(self):
        event = {
            "cwd": str(self.root),
            "session_id": self.uid,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "private prompt",
            "transcript_path": None,
        }
        hooks.record("codex", event)
        (path,) = hooks.directory().glob("*.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(event["prompt"], path.read_text())
        self.assertEqual(set(json.loads(path.read_text())), {"cwd", "event", "transcript"})
        hub = Sessions(self.roots)
        (row,) = hub.list_sessions(False)[0]
        self.assertFalse(row["can_send"] or row["can_interrupt"])
        self.assertEqual(row["state"], "working")
        hooks.record("codex", {**event, "hook_event_name": "SessionEnd"})
        self.assertFalse(path.exists())
        agy = {
            "workspacePaths": [str(self.root)],
            "conversationId": self.uid,
            "hookEventName": "Stop",
            "transcriptPath": None,
        }
        with patch.dict(os.environ, {"AGENT_REMOTE_MANAGED": "1"}):
            hooks.record("agy", agy)
        self.assertEqual(hooks.discover(), [])
        hooks.record("agy", agy)
        self.assertEqual(hooks.discover()[0].state, "idle")
        (path,) = hooks.directory().glob("*.json")
        old = time.time() - hooks.MAX_AGE - 1
        os.utime(path, (old, old))
        self.assertEqual(hooks.discover(), [])

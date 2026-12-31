import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import call, patch
from uuid import uuid4

from agent_remote_mcp import cmux, transcripts
from agent_remote_mcp.backend import Live, Terminal
from agent_remote_mcp.local import run
from agent_remote_mcp.server import Details
from agent_remote_mcp.sessions import Sessions

UID = "12345678-0000-4000-8000-0000abcdef12"
SURFACE = str(uuid4()).upper()
WORKSPACE = str(uuid4()).upper()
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
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "CMUX_SURFACE_ID": SENDER,
                    "CODEX_HOME": str(self.home / ".codex"),
                    "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
                },
            )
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
        self.session = Live(
            "codex",
            UID,
            self.root,
            "Tests",
            "working",
            terminal=Terminal("cmux", SURFACE, "Work", True),
        )
        self.hub = Sessions(self.roots, "cmux")
        self.enterContext(patch("agent_remote_mcp.cmux.cmux", return_value={"windows": []}))
        self.enterContext(patch("agent_remote_mcp.sessions.claude_sessions", return_value=[]))
        self.enterContext(patch("agent_remote_mcp.codex.discover", return_value=[]))

    def test_slash_commands_bypass_the_inbox_and_native_queue(self):
        command = r"/rename Café \n demo"
        for agent, marker in [("codex", "›"), ("claude", "❯"), ("agy", ">")]:
            session = replace(self.session, agent=agent, pid=44, state="idle")
            native = [replace(session, terminal=None, loaded=True)] if agent == "codex" else []
            idle = {**INPUT, "lifecycle": "idle", "workspace_id": WORKSPACE}
            draft = {**idle, "state": "draft", "blocks_typing": True}
            calls = []
            if agent == "agy":
                idle["state"] = draft["state"] = "unknown"
                calls.append(call("cmux", "read-screen", "--surface", SURFACE))
            with (
                self.subTest(agent=agent),
                patch.object(cmux, "discover", return_value=[session]),
                patch.object(cmux, "rpc", side_effect=[idle, draft, idle, {}]) as rpc,
                patch.object(cmux, "run") as run,
                patch.object(cmux.time, "sleep"),
                patch("agent_remote_mcp.codex.discover", return_value=native),
                patch("agent_remote_mcp.codex.message") as queue,
                patch.object(cmux, "message") as inbox,
            ):
                prompt = ["> "] if agent == "agy" else []
                run.side_effect = prompt + ["OK", f"{marker}\u00a0{command}\n", "OK"] + prompt
                receipt = self.hub.send(session.id, command)
                rpc.assert_called_with(
                    "surface.action",
                    action="rename",
                    workspace_id=WORKSPACE,
                    surface_id=SURFACE,
                    title=r"Café \n demo",
                )
                self.assertNotIn("message_id", receipt)
                self.assertEqual(receipt["session_id"], session.id)
                self.assertEqual(
                    run.call_args_list,
                    calls
                    + [
                        call("cmux", "send", "--surface", SURFACE, "--paste", "--", command),
                        call("cmux", "read-screen", "--surface", SURFACE),
                        call("cmux", "send-key", "--surface", SURFACE, "enter"),
                    ]
                    + calls,
                )
                queue.assert_not_called()
                inbox.assert_not_called()

    def test_workspace_name_follows_only_its_single_tab_and_only_after_server_launch(self):
        tab = {"type": "terminal", "id": SURFACE}
        other = {"type": "browser", "id": str(uuid4())}
        title = "--example"
        rename_tab = call(
            "surface.action",
            action="rename",
            workspace_id=WORKSPACE,
            surface_id=SURFACE,
            title=title,
        )
        rename_workspace = call("workspace.rename", workspace_id=WORKSPACE, title=title)
        marker = cmux.workspace_marker(WORKSPACE)
        assert marker
        for owned, panes, expected in [
            (False, [[tab]], [rename_tab]),
            (True, [[tab, other]], [rename_tab]),
            (True, [[tab], [other]], [rename_tab]),
            (True, [[other]], [rename_tab]),
            (True, [[tab]], [rename_tab, rename_workspace]),
        ]:
            if owned:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
            workspace = {"id": WORKSPACE, "panes": [{"surfaces": tabs} for tabs in panes]}
            with (
                self.subTest(owned=owned, panes=panes),
                patch.object(cmux, "workspaces", return_value=[workspace]),
                patch.object(cmux, "rpc") as rpc,
            ):
                cmux.sync_name(SURFACE, WORKSPACE, title)
                self.assertEqual(rpc.call_args_list, expected)

    def test_title_failure_reports_submitted_command_without_replaying_it(self):
        session = replace(self.session, pid=44, state="idle")
        idle = {**INPUT, "lifecycle": "idle", "workspace_id": WORKSPACE}
        draft = {**idle, "state": "draft", "blocks_typing": True}
        with (
            patch.object(cmux, "discover", return_value=[session]),
            patch.object(cmux, "rpc", side_effect=[idle, draft, idle, ValueError("offline")]),
            patch.object(cmux, "run", side_effect=["OK", "› /rename Demo", "OK"]) as run,
            patch.object(cmux.time, "sleep"),
        ):
            receipt = self.hub.send(session.id, "/rename Demo")
            self.assertIn("submitted", receipt["delivery"])
            self.assertIn("Could not confirm cmux titles", receipt["delivery"])
            self.assertEqual(
                [c.args[1] for c in run.call_args_list], ["send", "read-screen", "send-key"]
            )

    def test_slash_commands_never_submit_a_draft_or_follow_a_replaced_agent(self):
        session = replace(self.session, pid=44, state="idle")
        idle = {**INPUT, "lifecycle": "idle"}
        draft = {**idle, "state": "draft", "blocks_typing": True}
        with (
            patch.object(self.hub, "resolve", return_value=(session, self.root)),
            patch.object(cmux, "discover", return_value=[session]) as live,
            patch.object(cmux, "rpc") as rpc,
            patch.object(cmux, "run") as run,
            patch.object(cmux.time, "sleep"),
        ):
            for change in (
                draft,
                {"agent": False},
                {"waiting_on_human": True},
                {"blocks_typing": True},
                {"state": "unknown"},
                {"lifecycle": "running"},
            ):
                rpc.return_value = idle | change
                with self.assertRaises(ValueError):
                    self.hub.send(session.id, "/status")
            run.assert_not_called()
            for current, after in [
                (replace(session, pid=45), draft),
                (replace(session, uid=str(uuid4())), draft),
                (session, {**draft, "waiting_on_human": True}),
                (session, draft),
            ]:
                live.side_effect = [[session], [current]]
                rpc.side_effect = [idle, after]
                run.return_value = "› /status edited"
                with self.assertRaises(ValueError):
                    self.hub.send(session.id, "/status")
                self.assertEqual(run.call_args_list[0].args[1], "send")
                self.assertNotIn("send-key", [c.args[1] for c in run.call_args_list])
                run.reset_mock()

    def test_interactive_launch_uses_terminal_path_and_literal_arguments(self):
        task = "--help\n'quoted' $(touch should-not-run)\t$HOME"
        flags = ("--model", "test model")
        bundle = self.home / "bundle"
        bundle.mkdir()
        env = {"PATH": str(self.home), "CMUX_BUNDLED_CLI_PATH": str(bundle / "cmux")}

        def respond(method, **params):
            if method == "system.ping":
                return {"pong": True}
            if method == "surface.input_state":
                return INPUT
            self.assertEqual(method, "workspace.create")
            self.assertFalse(params["focus"])
            self.assertNotIn("title", params)
            self.assertEqual(params["cwd"], str(self.root))
            self.assertNotIn(task, json.dumps(params))
            self.assertNotIn(flags[1], params["initial_command"])
            command = shlex.split(params["initial_command"])
            result = subprocess.check_output(command, cwd=self.root, env=env)
            self.assertEqual(json.loads(result), [*flags, *prompt])
            self.assertFalse(Path(command[-1]).exists())
            return {"surface_id": SURFACE, "workspace_id": WORKSPACE}

        for agent in ("claude", "codex", "agy"):
            program = (bundle if agent == "agy" else self.home) / agent
            program.write_text(
                f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n"
            )
            program.chmod(0o700)
            prompt = [f"--prompt-interactive={task}"] if agent == "agy" else ["--", task]
            self.hub.direct.spawn_args = {agent: flags}
            row = {**self.row, "agent": agent}
            other = {**row, "surface_id": str(uuid4()), "session_id": str(uuid4())}
            with (
                self.subTest(agent=agent),
                patch.object(cmux, "rpc", side_effect=respond),
                patch.object(cmux, "active_rows", side_effect=[[other], [other, row], [row]]),
                patch.object(cmux.time, "sleep"),
            ):
                launch = self.hub.spawn("project", agent, task)
                marker = cmux.workspace_marker(WORKSPACE)
                assert marker
                self.assertEqual(marker.read_bytes(), b"")
                self.assertEqual(launch["launch_id"], f"{agent}/{UID}")
                self.assertTrue(launch["has_screen"] and launch["can_send"])
                (listed,), _ = self.hub.list_sessions(False)
                self.assertEqual(listed["id"], launch["launch_id"])
                self.assertFalse(self.hub.direct.jobs)
                self.assertFalse((self.root / "should-not-run").exists())

    def test_offline_fallback_never_retries_an_uncertain_launch(self):
        ping = {"pong": True}
        with (
            patch.object(self.hub.direct, "spawn") as direct,
            patch.object(cmux, "rpc") as rpc,
        ):
            rpc.side_effect = ValueError("offline")
            self.hub.spawn("project", "codex", "test")
            direct.assert_called_once_with(self.root, "codex", "test")
            direct.reset_mock()
            for result in (ValueError("timeout"), {}, {"surface_id": "bad"}):
                rpc.side_effect = [ping, result]
                with self.assertRaisesRegex(ValueError, "before retrying"):
                    self.hub.spawn("project", "codex", "test")
            rpc.side_effect = [ping, {"surface_id": SURFACE}, ValueError("offline")]
            with patch.object(cmux.time, "monotonic", side_effect=[0, 16]):
                launch = self.hub.spawn("project", "codex", "test")
            self.assertIsNone(launch["launch_id"])
            self.assertEqual(launch["startup"], "workspace_created")
            self.assertEqual(launch["task_status"], "not_submitted")
            self.assertFalse(launch["can_send"] or launch["can_interrupt"])
            direct.assert_not_called()

    def test_launch_refuses_another_agent_or_project_on_the_same_surface(self):
        for row in ({**self.row, "agent": "agy"}, {**self.row, "cwd": str(self.home)}):
            with (
                patch.object(cmux, "rpc", side_effect=[{"pong": True}, INPUT, INPUT]),
                patch.object(cmux, "active_rows", return_value=[row]),
                self.assertRaisesRegex(ValueError, "Unexpected agent or project"),
            ):
                self.hub.spawn("project", "codex", "test")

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
        with patch("agent_remote_mcp.cmux.cmux", side_effect=values):
            self.assertEqual(cmux.discover(), [self.session])

    def test_scope_and_exact_ids(self):
        forbidden = {
            **self.row,
            "cwd": str(self.home / "project-other"),
            "session_id": str(uuid4()),
        }
        allowed = {**self.row, "cwd": str(self.root / "src")}
        with patch("agent_remote_mcp.cmux.active_rows", return_value=[forbidden, allowed]):
            session, root = self.hub.resolve("codex/" + UID)
            self.assertEqual(session.summary(root)["directory"], "src")
            for invalid in [
                "abcdef",
                "12345678",
                "Tests",
                SURFACE,
                "claude/" + UID,
                "codex/" + forbidden["session_id"],
            ]:
                with self.assertRaises(ValueError):
                    self.hub.resolve(invalid)
        with patch("agent_remote_mcp.cmux.active_rows", return_value=[self.row, self.row]):
            session, _ = self.hub.resolve("codex/" + UID)
            self.assertEqual(cmux.target(session), SURFACE)

    def test_claude_native_root_and_cmux_subdirectory_share_one_inbox(self):
        native = Live("claude", UID, self.root, "Review", "idle", pid=42)
        subdir = self.root / "docs/design"
        subdir.mkdir(parents=True)
        row = {**self.row, "agent": "claude", "cwd": str(subdir), "pid": 42, "workspace": "Work"}
        original = {
            "sender_surface_id": SENDER,
            "recipient_surface_id": SURFACE,
            "id": "ab123456-test",
            "state": "read",
        }
        with (
            patch("agent_remote_mcp.sessions.claude_sessions", return_value=[native]),
            patch("agent_remote_mcp.cmux.active_rows", return_value=[row]),
            patch("agent_remote_mcp.cmux.rpc", return_value=INPUT),
            patch(
                "agent_remote_mcp.cmux.cmux",
                side_effect=[{"messages": [original]}, {"messages": []}],
            ),
        ):
            self.assertEqual(cmux.discover()[0].pid, native.pid)
            rows, warnings = self.hub.list_sessions(False)
            self.assertEqual(warnings, [])
            self.assertEqual([s["id"] for s in rows], [native.id])
            details = self.hub.read(native.id, 1, False, "ab123456")
            self.assertEqual(details["project"], self.root.name)
            self.assertEqual(details["directory"], ".")
            self.assertEqual(details["workspace"], "Work")
            self.assertEqual(details["delivery"], "read")
            self.assertTrue(details["can_send"])

    def test_existing_session_in_nested_project_requires_native_and_foreground_match(self):
        parent = self.home / "workspace"
        child = parent / "repository"
        (child / ".git").mkdir(parents=True)
        hub = Sessions({p.name: p for p in (parent, child)}, "cmux")
        native = Live("claude", UID, parent, "Review", "idle", pid=42)
        row = {
            **self.row,
            "agent": "claude",
            "pid": 42,
            "tty": "pts/3",
            "workspace_id": WORKSPACE,
            "launch_backed": True,
            "launch_working_directory": str(parent),
            "cwd": str(child),
        }
        with (
            patch("agent_remote_mcp.sessions.claude_sessions", return_value=[native]) as reports,
            patch.object(cmux, "active_rows", return_value=[row]),
            patch.object(cmux, "foreground_pid", return_value=42) as foreground,
            patch.object(cmux, "rpc", return_value={**INPUT, "agent": False}),
        ):
            (listed,), warnings = hub.list_sessions(False)
            self.assertEqual(warnings, [])
            self.assertEqual((listed["id"], listed["project"]), (native.id, parent.name))
            self.assertTrue(listed["can_send"])
            self.assertEqual(hub.read(native.id, 1, False, None)["directory"], ".")
            foreground.assert_called_with("pts/3", "claude")
            marker = cmux.workspace_marker(WORKSPACE)
            assert marker
            self.assertFalse(marker.exists())

            for pid in (None, 43):
                foreground.return_value = pid
                rows, warnings = hub.list_sessions(False)
                self.assertEqual(rows, [])
                self.assertIn("conflicting projects", warnings[0])
            foreground.return_value = 42
            with self.assertRaises(ValueError):
                Sessions({parent.name: parent}, "cmux").resolve(native.id)
            reports.return_value = [native, replace(native, pid=43)]
            with self.assertRaises(ValueError):
                hub.resolve(native.id)
            reports.return_value = []
            self.assertEqual(hub.resolve(native.id)[1], child)

    def test_spawned_session_keeps_its_launch_project_inside_a_selected_repository(self):
        parent = self.home / "workspace"
        child = parent / "repository"
        (child / ".git").mkdir(parents=True)
        roots = {p.name: p for p in (parent, child)}
        native = Live("claude", UID, parent, "Tests", "idle", pid=42)
        row = {
            **self.row,
            "agent": "claude",
            "pid": 42,
            "workspace_id": WORKSPACE,
            "launch_backed": True,
            "launch_working_directory": str(parent),
            "cwd": str(parent),
        }

        def rpc(method, **params):
            if method == "system.ping":
                return {"pong": True}
            if method == "workspace.create":
                return {"surface_id": SURFACE, "workspace_id": WORKSPACE}
            self.assertEqual(method, "surface.input_state")
            self.assertEqual(params["surface_id"], SURFACE)
            return INPUT

        with (
            patch("agent_remote_mcp.sessions.claude_sessions", return_value=[native]) as reports,
            patch.object(cmux, "active_rows", return_value=[row]),
            patch.object(cmux, "rpc", side_effect=rpc),
            patch.object(cmux.shutil, "which", return_value="/bin/agent-msg"),
            patch.object(cmux, "run", return_value="sent 12345678 to agent: queued") as send,
            patch.object(cmux, "outgoing", return_value={"state": "delivered"}),
        ):
            hub = Sessions(roots, "cmux")
            launch = hub.spawn(parent.name, "claude", "test")
            sid = launch["launch_id"]
            self.assertEqual(sid, native.id)
            row["cwd"] = str(child)
            for server in (hub, Sessions(roots, "cmux")):
                (listed,), warnings = server.list_sessions(False)
                self.assertEqual(warnings, [])
                self.assertEqual(listed["id"], sid)
                self.assertEqual(listed["project"], parent.name)
                self.assertTrue(listed["can_send"])
                self.assertEqual(server.read(sid, 1, False, None)["directory"], ".")
            server.send(sid, "continue")
            send.assert_called_once_with(
                "agent-msg", SURFACE, "-", stdin="continue", extra_env=None
            )

            # A terminal can enter the repository before the first registration poll.
            reports.return_value = []
            self.assertEqual(hub.spawn(parent.name, "claude", "test")["project"], parent.name)
            self.assertEqual(hub.resolve(sid)[1], parent)
            reports.return_value = [native]
            for change in (
                {"pid": 43},
                {"pid": None},
                {"workspace_id": str(uuid4())},
                {"launch_working_directory": str(child)},
                {"launch_backed": False},
                {"cwd": str(self.root)},
                {"cwd": str(parent / "unselected")},
            ):
                with (
                    self.subTest(change=change),
                    patch.dict(row, change),
                    self.assertRaises(ValueError),
                ):
                    hub.send(sid, "ambiguous")
            with self.assertRaises(ValueError):
                Sessions({parent.name: parent}, "cmux").send(sid, "outside scope")
            send.assert_called_once()

    def test_unique_native_pid_picks_exact_surface_for_duplicate_conversation(self):
        native = Live("claude", UID, self.root, "Review", "working", pid=42)
        correct = {**self.row, "agent": "claude", "pid": 42}
        other = {**correct, "surface_id": str(uuid4()), "pid": 43, "updated_at": "2030"}
        with (
            patch("agent_remote_mcp.sessions.claude_sessions", return_value=[native, native]),
            patch("agent_remote_mcp.cmux.active_rows") as registry,
            patch.object(cmux, "outgoing", return_value={"state": "read"}),
            patch("agent_remote_mcp.cmux.rpc", return_value=INPUT),
            patch("agent_remote_mcp.cmux.shutil.which", return_value="/bin/agent-msg"),
            patch(
                "agent_remote_mcp.cmux.run", return_value="sent 12345678 to agent: queued"
            ) as send,
        ):
            for rows in ([other, correct], [correct, other]):
                registry.return_value = rows
                self.hub.send(native.id, "hello")
                send.assert_called_once_with(
                    "agent-msg", SURFACE, "-", stdin="hello", extra_env=None
                )
                send.reset_mock()
            registry.side_effect = [[correct, other], [other]]
            with self.assertRaisesRegex(ValueError, "terminal changed"):
                self.hub.send(native.id, "race")
            send.assert_not_called()

    def test_distinct_surfaces_without_a_unique_process_are_not_controllable(self):
        other = {**self.row, "surface_id": str(uuid4())}
        with patch("agent_remote_mcp.cmux.active_rows", return_value=[self.row, other]):
            (row,), _ = self.hub.list_sessions(False)
            self.assertFalse(row["can_send"] or row["can_interrupt"] or row["has_screen"])
            with self.assertRaises(ValueError):
                self.hub.send(row["id"], "ambiguous")

    def test_cmux_pid_does_not_override_an_explicit_session_id(self):
        native = Live("claude", str(uuid4()), self.root, "Review", "idle", pid=42)
        row = {**self.row, "agent": "claude", "pid": 42}
        with (
            patch("agent_remote_mcp.sessions.claude_sessions", return_value=[native]),
            patch("agent_remote_mcp.cmux.active_rows", return_value=[row]),
        ):
            self.assertFalse(self.hub.resolve(native.id)[0].can_send)
            self.assertEqual(cmux.target(self.hub.resolve("claude/" + UID)[0]), SURFACE)

    def test_legacy_names_and_busy_state(self):
        state_file = self.home / ".cache/agent-msg/agy" / f"{SURFACE}.json"
        state_file.parent.mkdir(parents=True)
        state_file.write_text('{"busy":false}')
        row = {**self.row, "agent": "antigravity"}
        with patch("agent_remote_mcp.cmux.active_rows", return_value=[row]):
            agy, _ = self.hub.resolve("agy/" + UID)
            self.assertEqual((agy.agent, agy.state), ("agy", "idle"))
        self.assertEqual(cmux.state({**row, "agent_lifecycle": "needsInput"}), "needs_input")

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
                    [r["text"] for r in transcripts.recent_replies(target, 3)], ["answer"]
                )
                outside = self.home / f"{UID}.jsonl"
                transcript.rename(outside)
                transcript.symlink_to(outside)
                self.assertEqual(transcripts.recent_replies(target, 3), [])

    def test_read_pending_prompt_and_protect_draft(self):
        with (
            patch("agent_remote_mcp.cmux.rpc", return_value={**INPUT, "waiting_on_human": True}),
            patch("agent_remote_mcp.cmux.run", return_value="Approve?") as cmd,
        ):
            self.assertEqual(cmux.screen(self.session), "Approve?")
            cmd.assert_called_once_with("cmux", "read-screen", "--surface", SURFACE)
        with (
            patch("agent_remote_mcp.cmux.rpc", return_value={**INPUT, "state": "nonempty"}),
            patch("agent_remote_mcp.cmux.run", return_value="draft"),
            self.assertRaises(ValueError),
        ):
            cmux.screen(self.session)

    def test_message_uses_stdin_and_exact_session(self):
        payload = "one\n--help\n'$HOME'"
        with (
            patch("agent_remote_mcp.cmux.shutil.which", return_value="/bin/agent-msg"),
            patch("agent_remote_mcp.cmux.rpc", return_value=INPUT),
            patch(
                "agent_remote_mcp.cmux.run", return_value="sent ABCD1234 to claude abcdef12: queued"
            ) as cmd,
            patch.object(cmux.time, "sleep"),
            patch.object(cmux, "outgoing", return_value={"state": "queued"}),
        ):
            receipt = cmux.message(replace(self.session, agent="claude"), payload)
            cmd.assert_called_once_with("agent-msg", SURFACE, "-", stdin=payload, extra_env=None)
            self.assertEqual(receipt["message_id"], "ABCD1234")
            self.assertEqual(receipt["delivery"], "queued")
            self.assertIn("Not delivered", receipt["delivery_note"])

    def test_safe_wake_for_stale_busy_flag_never_replays_message(self):
        session = replace(self.session, pid=42, state="idle")
        alert = "Check your cmux inbox."
        queued = {
            "state": "queued",
            "id": UID,
            "sender_surface_id": SENDER,
            "recipient_surface_id": SURFACE,
        }
        received = {**queued, "state": "read"}
        with (
            patch.object(cmux, "discover", return_value=[session]),
            patch.object(cmux, "foreground_pid", return_value=42),
            patch.object(
                cmux,
                "input_state",
                side_effect=[INPUT, INPUT, {**INPUT, "state": "draft", "draft_length": len(alert)}],
            ),
            patch.object(cmux, "inbox", side_effect=[[queued]] * 5 + [[received]]),
            patch.object(
                cmux, "run", side_effect=[json.dumps(queued), "› ", "OK", f"› {alert}", "OK"]
            ) as run,
            patch.object(cmux.time, "sleep"),
        ):
            receipt = cmux.message(session, "Work on the report")
            self.assertEqual(receipt["delivery"], "read")
            self.assertEqual(receipt["message_id"], UID[:8])
            self.assertEqual(
                [c.args[1] for c in run.call_args_list],
                ["agent", "read-screen", "send", "read-screen", "send-key"],
            )
            self.assertEqual(run.call_args_list[2].args[-1], alert)
            self.assertEqual(run.call_args_list[0].kwargs["stdin"], "Work on the report")
            run.assert_called_with("cmux", "send-key", "--surface", SURFACE, "enter")

    def test_idle_only_wake_stops_if_the_terminal_reports_work_before_paste(self):
        session = replace(self.session, pid=42, state="idle")
        with (
            patch.object(cmux, "discover", return_value=[session]),
            patch.object(cmux, "foreground_pid", return_value=42),
            patch.object(cmux, "input_state", return_value={**INPUT, "lifecycle": "running"}),
            patch.object(cmux, "run") as run,
        ):
            with self.assertRaises(ValueError):
                cmux.wake(session, UID, idle_only=True)
            run.assert_not_called()

    def test_queued_wake_never_submits_a_draft_dialog_partial_or_changed_target(self):
        session = replace(self.session, pid=42, state="idle")
        draft = {**INPUT, "state": "draft", "blocks_typing": True}
        for before, after, screen, new_pid in (
            (draft, draft, "› private", 42),
            ({**INPUT, "state": "dialog"}, draft, "› ", 42),
            (INPUT, draft, "› Check your", 42),
            (INPUT, draft, "› Check your cmux inbox.\n  another line", 42),
            (INPUT, draft, "› Check your cmux inbox. something else", 42),
            (INPUT, draft, "› Check your cmux inbox.", 55),
            (INPUT, {**draft, "waiting_on_human": True}, "› Check your cmux inbox.", 42),
        ):
            with (
                self.subTest(before=before, screen=screen, new_pid=new_pid),
                patch.object(cmux, "discover", return_value=[session]),
                patch.object(cmux, "foreground_pid", side_effect=[42, new_pid]),
                patch.object(cmux, "input_state", side_effect=[before, after]),
                patch.object(cmux, "outgoing", return_value={"state": "queued"}),
                patch.object(cmux, "run", side_effect=["› ", "OK", screen]) as run,
                patch.object(cmux.time, "sleep"),
            ):
                result = cmux.confirm(session, UID)
                self.assertEqual(result["delivery"], "queued")
                self.assertIn("Not delivered", result["delivery_note"])
                self.assertNotIn("private", result["delivery_note"])
                self.assertNotIn("send-key", [c.args[1] for c in run.call_args_list])
                if before != INPUT:
                    run.assert_not_called()

    def test_delivery_never_relies_on_optimistic_helper_text(self):
        session = replace(self.session, agent="claude")
        with (
            patch.object(cmux, "input_state", return_value=INPUT),
            patch.object(cmux.shutil, "which", return_value="/bin/agent-msg"),
            patch.object(cmux, "run", return_value="sent 12345678 to agent: it was nudged") as run,
            patch.object(
                cmux,
                "outgoing",
                side_effect=[{"state": "failed"}, cmux.InboxUnavailable(), {"state": "delivered"}],
            ),
        ):
            for expected in ("failed", "unknown", "delivered"):
                result = cmux.message(session, "Message")
                self.assertEqual(result["delivery"], expected)
                self.assertEqual(result["message_id"], "12345678")
            self.assertEqual(run.call_count, 3)

    def test_launch_detects_blocker_before_registration_without_exposing_output(self):
        def rpc(method, **params):
            if method == "system.ping":
                return {"pong": True}
            if method == "workspace.create":
                Path(shlex.split(params["initial_command"])[-1]).unlink()
                return {"surface_id": SURFACE, "workspace_id": WORKSPACE}
            return {**INPUT, "workspace_id": WORKSPACE, "state": "dialog"}

        with (
            patch.object(cmux, "rpc", side_effect=rpc),
            patch.object(cmux.time, "monotonic", side_effect=[0, 16]),
            patch.object(cmux, "run", return_value="Do you trust this folder?\nprivate example"),
            patch.object(self.hub.direct, "spawn") as direct,
        ):
            result = self.hub.spawn("project", "claude", "test")
            self.assertEqual(result["startup"], "agent_started")
            self.assertEqual(result["state"], "needs_input")
            self.assertEqual(result["waiting_for"], "workspace trust")
            self.assertEqual(result["task_status"], "unconfirmed")
            self.assertNotIn("private example", str(result))
            self.assertIsNone(result["launch_id"])
            direct.assert_not_called()

    def test_launch_uses_matching_foreground_agent_before_hooks_are_ready(self):
        current = replace(self.session, pid=42)
        with (
            patch.object(
                cmux,
                "rpc",
                side_effect=[
                    {"pong": True},
                    INPUT,
                    {**INPUT, "agent": False},
                    {**INPUT, "agent": False},
                ],
            ),
            patch.object(cmux, "discover", return_value=[current]),
            patch.object(cmux, "foreground_pid", return_value=42),
        ):
            launch = self.hub.spawn("project", "codex", "task")
            self.assertEqual(launch["launch_id"], current.id)

    def test_minimal_path_finds_cli_and_preserves_socket_override(self):
        program = self.home / ".local/bin/cmux"
        program.parent.mkdir(parents=True)
        program.write_text('#!/bin/sh\nprintf "%s" "$CMUX_SOCKET_PATH"\n')
        program.chmod(0o700)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "CMUX_SOCKET_PATH": "sample.sock"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(run("cmux", "ping"), "sample.sock")
            self.assertEqual(os.environ["PATH"], env["PATH"])

    def test_outside_cmux_sends_from_a_dedicated_unfocused_inbox(self):
        workspace = str(uuid4())
        created = {"workspace_id": workspace, "surface_id": SENDER}
        existing = {**created, "terminal": True, "agent": False}
        address = {"CMUX_WORKSPACE_ID": workspace, "CMUX_SURFACE_ID": SENDER}
        with (
            patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
            patch("agent_remote_mcp.cmux.input_state", return_value=INPUT),
            patch("agent_remote_mcp.cmux.rpc", side_effect=[created, existing]) as rpc,
            patch("agent_remote_mcp.cmux.shutil.which", return_value="/bin/agent-msg") as helper,
            patch(
                "agent_remote_mcp.cmux.run", return_value="sent ABCD1234 to agent: queued"
            ) as cmd,
        ):
            self.assertEqual(cmux.external_inbox(create=False), {})
            rpc.assert_not_called()
            with patch.object(cmux, "outgoing", return_value={"state": "delivered"}):
                cmux.message(replace(self.session, agent="claude"), "one")
            rpc.assert_called_once_with("workspace.create", cwd=str(self.home), focus=False)
            cmd.assert_called_once_with("agent-msg", SURFACE, "-", stdin="one", extra_env=address)
            helper.return_value = None
            cmd.return_value = json.dumps({"id": UID, "recipient_surface_id": SURFACE})
            with patch.object(cmux, "outgoing", return_value={"state": "read"}):
                cmux.message(self.session, "two")
            rpc.assert_called_with("surface.input_state", surface_id=SENDER)
            self.assertEqual(cmd.call_args.kwargs["extra_env"], address)
            self.assertNotIn("CMUX_SURFACE_ID", os.environ)
            self.assertEqual(cmux.external_inbox(create=False), address)
            original = {
                "sender_surface_id": SENDER,
                "recipient_surface_id": SURFACE,
                "id": UID,
                "state": "read",
            }
            reply = {
                "sender_surface_id": SURFACE,
                "recipient_surface_id": SENDER,
                "in_reply_to": UID,
                "body": "done",
            }
            with patch(
                "agent_remote_mcp.cmux.cmux",
                side_effect=[{"messages": [original]}, {"messages": [reply]}],
            ):
                self.assertEqual(
                    cmux.delivery(self.session, UID[:8])["direct_replies"][0]["text"], "done"
                )

    def test_replaces_a_closed_or_repurposed_inbox_on_send_only(self):
        addresses = [{"surface_id": str(uuid4()), "workspace_id": str(uuid4())} for _ in range(3)]
        with (
            patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
            patch(
                "agent_remote_mcp.cmux.rpc",
                side_effect=[
                    addresses[0],
                    ValueError("closed"),
                    addresses[1],
                    {**addresses[1], "agent": True, "terminal": True},
                    addresses[2],
                ],
            ),
        ):
            for item in addresses:
                sender = cmux.external_inbox(create=True)
                self.assertEqual(sender["CMUX_SURFACE_ID"], item["surface_id"])
                self.assertEqual(cmux.external_inbox(create=False), sender)
            path = self.home / ".cache/agent-remote-mcp/cmux-inbox"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o644)
            with self.assertRaises(cmux.InboxUnavailable):
                cmux.external_inbox(create=True)

    def test_native_message_when_helper_is_absent(self):
        payload = "follow up"
        with (
            patch.object(cmux, "outgoing", return_value={"state": "delivered"}),
            patch("agent_remote_mcp.cmux.shutil.which", return_value=None),
            patch("agent_remote_mcp.cmux.rpc", return_value=INPUT),
            patch(
                "agent_remote_mcp.cmux.run",
                return_value=json.dumps({"id": UID, "recipient_surface_id": SURFACE}),
            ) as cmd,
        ):
            result = cmux.message(self.session, payload)
            cmd.assert_called_once_with(
                "cmux",
                "agent",
                "message",
                SURFACE,
                "--json",
                "--",
                "-",
                stdin=payload,
                extra_env=None,
            )
            self.assertEqual(result["message_id"], UID[:8])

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
            "agent_remote_mcp.cmux.cmux",
            side_effect=[{"messages": [original]}, {"messages": [*others, reply]}],
        ):
            result = cmux.delivery(self.session, "12345678")
            self.assertEqual(result["direct_replies"], [{"time": "now", "text": "fixed"}])
        with (
            patch(
                "agent_remote_mcp.cmux.cmux",
                return_value={"messages": [{**original, "sender_surface_id": "other"}]},
            ),
            self.assertRaises(ValueError),
        ):
            cmux.delivery(self.session, "12345678")

    def test_only_missing_return_address_allows_polling_for_a_known_message(self):
        original = {"id": UID, "recipient_surface_id": SURFACE, "sender_surface_id": None}
        with (
            patch.object(self.hub, "resolve", return_value=(self.session, self.root)),
            patch("agent_remote_mcp.cmux.input_state", return_value=INPUT),
            patch("agent_remote_mcp.cmux.cmux") as inbox,
        ):
            inbox.return_value = {"messages": [original]}
            with self.assertRaises(cmux.InboxUnavailable):
                self.hub.read(self.session.id, 1, False, UID[:8])
            result = self.hub.read(self.session.id, 1, False, UID[:8], polling=True)
            self.assertNotIn("direct_replies", result)
            self.assertNotIn("delivery", result)
            for rows in ([], [original, original], [{**original, "sender_surface_id": "other"}]):
                inbox.return_value = {"messages": rows}
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    self.hub.read(self.session.id, 1, False, UID[:8], polling=True)

    def test_read_session_with_message_id_formats_cmux_reply_times(self):
        original = {
            "sender_surface_id": SENDER,
            "recipient_surface_id": SURFACE,
            "id": UID,
            "state": "read",
        }
        replies = [
            {
                "sender_surface_id": SURFACE,
                "recipient_surface_id": SENDER,
                "in_reply_to": UID,
                "created_at": created,
                "body": "answer",
            }
            for created in (1700000000.1256, 0, None)
        ]
        with (
            patch.object(self.hub, "resolve", return_value=(self.session, self.root)),
            patch("agent_remote_mcp.cmux.rpc", return_value=INPUT),
            patch(
                "agent_remote_mcp.cmux.cmux",
                side_effect=[
                    {"messages": [original]},
                    {"messages": replies},
                ],
            ),
        ):
            details = Details.model_validate(self.hub.read(self.session.id, 1, False, UID[:8]))
        self.assertEqual(details.delivery, "read")
        self.assertEqual(
            [r.time for r in details.direct_replies],
            ["2023-11-14T22:13:20.125+00:00", "1970-01-01T00:00:00.000+00:00", None],
        )

    def test_invalid_reply_time_is_omitted(self):
        for created in (True, float("nan"), 10**30, {}):
            with self.subTest(created=created):
                self.assertIsNone(cmux.reply_time(created))

    def test_escape_only_during_active_turn(self):
        with patch("agent_remote_mcp.cmux.rpc") as rpc, patch("agent_remote_mcp.cmux.run") as cmd:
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
                    cmux.interrupt(self.session)
            cmd.assert_not_called()
            rpc.return_value = INPUT
            cmux.interrupt(self.session)
            cmd.assert_called_once_with("cmux", "send-key", "--surface", SURFACE, "escape")

    def test_untracked_foreground_agents_use_only_the_inbox(self):
        info = {**INPUT, "agent": False, "lifecycle": "unknown"}
        for agent in ("claude", "codex", "agy"):
            session = replace(
                self.session,
                agent=agent,
                pid=42,
                terminal=Terminal("cmux", SURFACE, "work", True, tty="ttys123"),
            )
            ps = f"42 42 42 {os.getuid()} S+ ttys123 /bin/{agent}"
            with (
                self.subTest(agent=agent),
                patch.object(cmux, "discover", return_value=[session]),
                patch.object(cmux, "rpc", return_value=info),
                patch.object(cmux.shutil, "which", return_value="/bin/agent-msg"),
                patch.object(cmux, "run", return_value=ps) as run,
            ):
                (row,), _ = self.hub.list_sessions(False)
                self.assertTrue(row["can_send"] and row["has_screen"])
                self.assertFalse(row["can_interrupt"])
                run.side_effect = [ps, "answer", ps]
                self.assertEqual(cmux.screen(session), "answer")
                run.side_effect = [ps, json.dumps({"recipient_surface_id": SURFACE, "id": UID})]
                with patch.object(cmux, "outgoing", return_value={"state": "delivered"}):
                    receipt = self.hub.send(session.id, "hello")
                self.assertEqual(receipt["message_id"], UID[:8])
                run.assert_called_with(
                    "cmux",
                    "agent",
                    "message",
                    SURFACE,
                    "--json",
                    "--",
                    "-",
                    stdin="hello",
                    extra_env=None,
                )
                run.reset_mock()
                with self.assertRaises(ValueError):
                    cmux.interrupt(session)
                with self.assertRaises(ValueError):
                    cmux.slash_command(replace(session, state="idle"), "/status")
                run.assert_not_called()

    def test_stale_registration_never_grants_access_to_a_shell_or_different_process(self):
        user = os.getuid()
        session = replace(
            self.session, pid=42, terminal=Terminal("cmux", SURFACE, "work", True, tty="ttys123")
        )
        info = {**INPUT, "agent": False, "lifecycle": "unknown"}
        valid = f"42 42 42 {user} S+ ttys123 /bin/codex"
        shell = f"42 42 42 {user} S+ ttys123 /bin/zsh"
        with (
            patch.object(cmux, "discover", return_value=[session]),
            patch.object(cmux, "rpc", return_value=info),
            patch.object(cmux, "run") as run,
        ):
            for result in (
                shell,
                "",
                valid.replace("42 42 42", "42 42 99"),
                valid.replace("42", "43"),
                valid.replace("ttys123", "ttys222"),
                valid.replace("S+", "Z"),
                f"42 42 42 {user + 1} S+ ttys123 codex",
            ):
                run.return_value = result
                (row,), _ = self.hub.list_sessions(False)
                self.assertFalse(row["can_send"] or row["has_screen"])
                with self.assertRaises(ValueError):
                    cmux.screen(session)
                with self.assertRaises(ValueError):
                    self.hub.send(session.id, "hello")
            self.assertTrue(all(c.args[0] == "ps" for c in run.call_args_list))
            run.side_effect = [valid, "shell output", shell]
            with self.assertRaisesRegex(ValueError, "changed"):
                cmux.screen(session)
            run.side_effect = [valid]
            with (
                patch.object(cmux, "rpc", return_value={**info, "state": "dialog"}),
                self.assertRaises(ValueError),
            ):
                self.hub.send(session.id, "hello")

    def test_restored_agy_requires_the_exact_conversation_and_directory(self):
        row = {
            **self.row,
            "agent": "antigravity",
            "pid": 12,
            "stored_pid_exists": False,
            "active_for_surface": False,
        }
        tab = {"type": "terminal", "id": SURFACE, "tty": "ttys123"}
        workspace = {"id": WORKSPACE, "panes": [{"surfaces": [tab]}]}
        ps = f"42 42 42 {os.getuid()} S+ ttys123 /bin/agy"
        args = f"agy --conversation {UID}"
        cwd = f"p42\nn{self.root}\n"
        with (
            patch.object(cmux, "cmux", return_value={"sessions": [row]}),
            patch.object(cmux, "workspaces", return_value=[workspace]),
            patch.object(cmux, "run") as run,
        ):
            run.side_effect = [ps, args, cwd]
            (session,) = cmux.discover()
            self.assertEqual(session.id, "agy/" + UID)
            self.assertEqual(session.pid, 42)
            self.assertEqual(cmux.target(session), SURFACE)
            with patch.object(cmux, "rpc", return_value=INPUT):
                self.assertFalse(cmux.input_state(session)["agent"])
            for result in (
                [ps, args + "x"],
                [ps, "agy --conversation " + str(uuid4())],
                [ps, "agy --prompt " + UID],
                [ps, args, "n/elsewhere"],
                [ps.replace("agy", "zsh")],
                [ValueError("exited")],
            ):
                run.side_effect = result
                self.assertEqual(cmux.discover(), [])

    def test_unconfirmed_foreground_and_human_prompts_remove_controls(self):
        with (
            patch("agent_remote_mcp.cmux.discover", return_value=[self.session]),
            patch("agent_remote_mcp.cmux.rpc") as rpc,
            patch("agent_remote_mcp.cmux.run") as command,
        ):
            for condition in [{"agent": False}, {"waiting_on_human": True}]:
                rpc.return_value = {**INPUT, **condition}
                row = self.hub.list_sessions(False)[0][0]
                self.assertFalse(row["can_send"] or row["can_interrupt"])
                detail = self.hub.read(row["id"], 2, False, None)
                if condition.get("waiting_on_human"):
                    self.assertEqual(detail["state"], "needs_input")
                else:
                    self.assertFalse(detail["has_screen"])
                with self.assertRaises(ValueError):
                    self.hub.send(row["id"], "test")
            command.assert_not_called()

    def test_agy_unknown_state_requires_a_recognized_empty_prompt(self):
        agy = replace(self.session, agent="agy")
        with (
            patch("agent_remote_mcp.cmux.rpc", return_value={**INPUT, "state": "unknown"}),
            patch("agent_remote_mcp.cmux.run") as cmd,
        ):
            cmd.return_value = "> unfinished"
            with self.assertRaises(ValueError):
                cmux.interrupt(agy)
            cmd.assert_called_once_with("cmux", "read-screen", "--surface", SURFACE)
            cmd.return_value = "> Auto mode: normal (shift+tab to cycle)"
            cmux.interrupt(agy)
            cmd.assert_called_with("cmux", "send-key", "--surface", SURFACE, "escape")

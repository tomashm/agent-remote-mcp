import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agent_remote_mcp import cmux, herdr, placement
from agent_remote_mcp.backend import Live, Terminal
from agent_remote_mcp.missions import Missions
from agent_remote_mcp.placement import Destination
from agent_remote_mcp.sessions import Sessions


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(os.environ, HOME=str(self.home), PATH=str(self.home), clear=True)
        )
        self.root = self.home / "sample"
        self.other = self.home / "example"
        self.nested = self.root / "module"
        self.roots = {p.name: p for p in (self.root, self.other, self.nested)}
        for folder in self.roots.values():
            (folder / ".git").mkdir(parents=True)
        self.config = self.home / ".config/agent-remote-mcp/placement.toml"
        self.config.parent.mkdir(parents=True)
        self.config.touch(mode=0o600)
        self.windows = [str(uuid4()) for _ in range(3)]
        self.workspaces = [str(uuid4()) for _ in self.windows]
        self.tree = {
            "windows": [
                {
                    "id": win.upper(),
                    "key": i == 0,
                    "workspaces": [{"id": self.workspaces[i].upper()}],
                }
                for i, win in enumerate(self.windows)
            ]
        }
        self.enterContext(patch.object(cmux, "cmux", return_value=self.tree))
        self.live = []
        self.enterContext(patch.object(cmux, "discover", return_value=self.live))
        self.fallback = Destination(self.windows[0], "last_active")

    def add(self, index, cwd, uid=None):
        terminal = Terminal(
            "cmux", str(uuid4()), "Same label", True, workspace_id=self.workspaces[index]
        )
        session = Live(
            "codex", uid or str(uuid4()), cwd, "Same title", "working", terminal=terminal
        )
        self.live.append(session)
        return session

    def choose(self, parent=None, mission=()):
        return placement.choose("cmux", self.root, self.roots, parent, mission)

    def test_priority_and_ambiguity(self):
        self.assertEqual(self.choose(), self.fallback)
        self.add(1, self.nested)
        self.assertEqual(self.choose(), Destination(self.windows[1], "related"))
        lead = self.add(1, self.root)
        self.add(2, self.root)
        self.assertEqual(self.choose(), self.fallback)
        self.add(2, self.root)
        self.assertEqual(self.choose(), Destination(self.windows[2], "project"))
        parent = self.add(0, self.other)
        self.assertEqual(self.choose(None, (lead.id,)), Destination(self.windows[1], "mission"))
        self.assertEqual(self.choose(parent.id, (lead.id,)), Destination(self.windows[0], "parent"))
        self.add(2, self.root, parent.uid)
        self.assertEqual(self.choose(parent.id), self.fallback)
        self.assertEqual(self.choose(parent.title), Destination(self.windows[2], "project"))

    def test_verified_worktrees_share_window_without_granting_access(self):
        def linked(name):
            path = self.home / name
            path.mkdir()
            admin = self.root / ".git/worktrees" / name
            admin.mkdir(parents=True)
            (path / ".git").write_text(f"gitdir: {admin}")
            (admin / "commondir").write_text("../..")
            (admin / "gitdir").write_text(str(path / ".git"))
            return path

        branch = linked("branch")
        self.add(1, branch)
        expected = Destination(self.windows[1], "project")
        self.assertEqual(self.choose(), expected)
        second = linked("second")
        self.assertEqual(placement.choose("cmux", second, {second.name: second}), expected)
        self.assertNotIn(branch.name, self.roots)
        (self.root / ".git/worktrees/branch/gitdir").write_text(str(self.root))
        self.assertEqual(self.choose(), self.fallback)

    def test_local_overrides_require_live_id(self):
        self.add(1, self.other)
        self.assertEqual(self.choose(), self.fallback)
        self.config.write_text('related = [["sample","example"]]\n')
        self.assertEqual(self.choose(), Destination(self.windows[1], "related"))
        self.config.write_text('mode="default"\n')
        self.assertEqual(self.choose(), self.fallback)
        self.config.write_text(f'[cmux]\nsample="{self.windows[2]}"\n')
        self.assertEqual(self.choose(), Destination(self.windows[2], "configured"))
        self.tree["windows"].pop()
        self.assertEqual(self.choose(), self.fallback)
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            self.choose()

    def test_cmux_creation_is_unfocused_and_unnamed(self):
        parent = self.add(2, self.root)
        hub = Sessions(self.roots, "cmux")
        self.addCleanup(hub.direct.close)

        def rpc(method, **params):
            if method == "system.ping":
                return {"pong": True}
            if method == "workspace.create":
                self.assertEqual(params["window_id"], self.windows[2])
                self.assertNotIn("title", params)
                self.assertIs(params["focus"], False)
                spawned = self.add(2, self.root)
                return {"surface_id": spawned.terminal.target, "workspace_id": self.workspaces[2]}
            self.assertEqual(method, "surface.input_state")
            return {
                "terminal": True,
                "surface_id": params["surface_id"],
                "agent": True,
                "state": "empty",
                "lifecycle": "idle",
            }

        with patch.object(cmux, "rpc", side_effect=rpc), patch.object(cmux, "capabilities"):
            result = hub.spawn("sample", "codex", "test", parent_session_id=parent.id)
        self.assertEqual(result["placement_reason"], "parent")
        self.assertEqual(result["placement_id"], self.windows[2])
        self.assertEqual(result["title"], self.live[-1].title)

    def test_mission_uses_registered_session_id(self):
        hub = Sessions(self.roots, "cmux")
        self.addCleanup(hub.direct.close)
        tracker = Missions(hub)
        first = self.add(1, self.root)
        with patch.object(hub, "spawn", return_value={"id": first.id, "state": "working"}) as spawn:
            start = tracker.spawn("sample", "codex", "start", False, None, None)
            tracker.spawn("sample", "claude", "assist", False, start["mission_id"], None)
            self.assertEqual(spawn.call_args.kwargs["mission"], (first.id,))

    def test_herdr_preserves_operator_name_and_uses_only_ids(self):
        hub = Sessions(self.roots, "herdr")
        self.addCleanup(hub.direct.close)
        row = {
            "workspace_id": "w2",
            "pane_id": "w2:p3",
            "tab_id": "w2:t2",
            "terminal_id": "term_new",
            "cwd": str(self.root),
            "agent": "codex",
            "agent_status": "idle",
            "agent_session_id": str(uuid4()),
            "interactive_ready": True,
            "name": "owner-label",
        }
        windows = [
            {"workspace_id": "w1", "focused": True},
            {"workspace_id": "w2", "label": "Workspace"},
        ]
        running = dict(row, agent_status="working")
        self.config.write_text('[herdr]\nsample="w2"')
        with (
            patch.object(herdr, "command") as command,
            patch.object(herdr, "token_hex", return_value="test"),
            patch.object(herdr, "run", return_value="progress"),
        ):
            command.side_effect = [
                {"workspaces": windows},
                {"root_pane": row},
                {"agent": dict(row, name="codex-test")},
                {"agent": row},
                {"agent": running},
                {"snapshot": {"agents": [running], "workspaces": windows}},
            ]
            result = hub.spawn("sample", "codex", "test")
            calls = [c.args for c in command.call_args_list]
            self.assertEqual(
                calls[1],
                ("tab", "create", "--workspace", "w2", "--cwd", str(self.root), "--no-focus"),
            )
            self.assertFalse(any("rename" in c for c in calls))
            self.assertIn(("agent", "prompt", "w2:p3", "test"), calls)
            self.assertEqual(result["placement_reason"], "configured")
            self.assertEqual(result["title"], "owner-label")
            self.assertEqual(result["workspace"], "Workspace")
            self.assertEqual(result["id"], "codex/" + row["agent_session_id"])
            running.pop("interactive_ready")
            running.pop("name")
            running["terminal_title_stripped"] = "Live title"
            command.side_effect = None
            command.return_value = {"snapshot": {"agents": [running], "workspaces": windows}}
            (session,), _ = hub.list_sessions(False)
            self.assertEqual(session["id"], result["id"])
            self.assertEqual(session["title"], "Live title")
            self.assertTrue(session["can_send"])

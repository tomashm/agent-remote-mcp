import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError
from test_direct import AGENTS, install_stubs

from agent_remote_mcp import cmux, delegation, herdr, placement, rules, side
from agent_remote_mcp.backend import Startup
from agent_remote_mcp.chief import Chief, Settings
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions

CONFIG = '''rules = """
Check the diff.
Run tests.
"""

[projects]
example = """
* Check the diff.
Work offline.
"""
other = "Use the simulator."
'''
TASK = "Review this change.\nKeep the report short."


class WorkingRulesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / "example"
        self.root.mkdir()
        env = install_stubs(self.root)
        env.update(
            HOME=str(self.home),
            CODEX_HOME=str(self.home / "codex"),
            CLAUDE_CONFIG_DIR=str(self.home / "claude"),
        )
        self.enterContext(patch.dict(os.environ, env))
        self.path = self.home / ".config/agent-remote-mcp/rules.toml"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(CONFIG)
        self.path.chmod(0o600)
        self.hub = Sessions({"example": self.root})
        self.addCleanup(self.hub.direct.close)

    def test_compare_only_the_selected_cli_and_reload_between_launches(self):
        claude = self.home / "claude/CLAUDE.md"
        codex = self.home / "codex/AGENTS.md"
        agy = self.home / ".gemini/GEMINI.md"
        for path in (claude, codex, agy):
            path.parent.mkdir()
        claude.write_text("* Check   the diff.\nPrivate note.")
        codex.symlink_to(claude)
        agy.write_text("1. Run tests.\nDo not Check the diff.")
        for agent in ("claude", "codex"):
            self.assertEqual(rules.load_rules().text("example", agent), "Run tests.\nWork offline.")
        self.assertEqual(
            rules.load_rules().text("example", "agy"), "Check the diff.\nWork offline."
        )
        codex.with_name("AGENTS.override.md").write_text("Run tests.")
        self.assertEqual(
            rules.load_rules().text("other", "codex"), "Check the diff.\nUse the simulator."
        )
        self.path.write_text('rules = "Run tests."')
        self.assertEqual(rules.launch_prompt("example", "agy", TASK), TASK)
        self.path.unlink()
        self.assertEqual(rules.launch_prompt("example", "claude", TASK), TASK)

    async def test_autonomy_is_opt_in_and_precedes_custom_rules(self):
        self.path.unlink()
        server = build_server(self.hub)
        guide = (server.instructions or "") + " ".join(
            tool.description or "" for tool in await server.list_tools()
        )
        self.assertNotIn("Resolve routine issues independently", guide)
        self.assertNotIn("choose safe defaults", guide)
        for level, prompt in rules.PROMPTS.items():
            self.assertNotIn(prompt, guide)
            self.path.write_text(f'autonomy = "{level}"\n')
            self.path.chmod(0o600)
            for agent in AGENTS:
                self.assertEqual(
                    rules.launch_prompt("example", agent, TASK),
                    f"[Working rules]\n{prompt}\n\n[Task]\n{TASK}",
                )
        self.path.write_text('autonomy = "normal"\n' + CONFIG)
        self.assertEqual(
            rules.load_rules().text("example"),
            rules.PROMPTS["normal"] + "\nCheck the diff.\nRun tests.\nWork offline.",
        )
        self.path.write_text('autonomy = "unknown"')
        with self.assertRaisesRegex(ValueError, "Invalid rules"):
            rules.launch_prompt("example", "codex", TASK)

    async def test_terminal_launch_keeps_task_and_decision_hint(self):
        helpers = self.path.with_name("helpers.toml")
        helpers.write_text("guide_agents = true")
        helpers.chmod(0o600)
        cli = "agent-remote decide --port 8377"
        for adapter in (cmux, herdr):
            self.hub.adapter = "cmux" if adapter is cmux else "herdr"
            server = build_server(self.hub, decision_cli=cli)
            with (
                patch.object(
                    placement, "choose", return_value=placement.Destination(None, "default")
                ),
                patch.object(
                    adapter, "spawn", return_value=Startup("demo", True, None, "submitted")
                ) as launch,
            ):
                await server.call_tool(
                    "spawn_agent", {"project": "example", "agent": "agy", "task": TASK}
                )
            prompt = launch.call_args.args[2]
            self.assertTrue(
                prompt.startswith(
                    "[Working rules]\nCheck the diff.\nRun tests.\nWork offline.\n\n[Task]\n" + TASK
                )
            )
            self.assertEqual(prompt.count(cli), 1)
            self.assertEqual(rules.original_task(prompt), TASK)

    async def test_native_cli_and_one_shot_receive_the_rules_once(self):
        async def reply(sid):
            async with asyncio.timeout(5):
                while (result := self.hub.direct.read(sid, 1, False, None))["state"] == "working":
                    await asyncio.sleep(0.01)
            return result["replies"][0]["text"]

        server = build_server(self.hub)
        self.hub.direct.context_projects.add("example")
        for agent in AGENTS:
            for once in (False, True):
                args = {"project": "example", "agent": agent, "task": TASK, "one_shot": once}
                launch = await server.call_tool("spawn_agent", args)
                assert isinstance(launch, tuple) and isinstance(launch[1], dict)
                self.assertEqual(launch[1]["title"], " ".join(TASK.split()))
                sid = launch[1]["launch_id"]
                self.assertEqual(
                    await reply(sid),
                    "first [Working rules]\nCheck the diff.\nRun tests.\nWork offline.\n\n[Task]\n"
                    + TASK,
                )
                self.assertEqual(
                    self.hub.direct.conversations(self.root, sid)[sid][0]["text"], TASK
                )
                if not once:
                    self.hub.direct.send(sid, "Continue")
                    self.assertEqual(await reply(sid), "continued Continue")

    async def test_invalid_rules_stop_before_launch_without_echoing_them(self):
        server = build_server(self.hub)
        with patch.object(self.hub, "spawn") as launch:
            for value in ("x" * 1001, "token=synthetic", "private\x1b[0m"):
                self.path.write_text("rules = " + json.dumps(value))
                with self.assertRaises(ToolError) as error:
                    await server.call_tool(
                        "spawn_agent", {"project": "example", "agent": "codex", "task": TASK}
                    )
                self.assertNotIn(value, str(error.exception))
            launch.assert_not_called()
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private file"):
            rules.load_rules().text("example")

    def test_isolated_advice_and_delegation_share_rules_without_extending_authority(self):
        chief = Chief(Settings(enabled=True))
        build_server(self.hub, chief=chief)
        self.addCleanup(chief.close)
        (self.home / "claude").mkdir()
        (self.home / "claude/CLAUDE.md").write_text("Run tests.")
        chief.inbox.record("example", "a", "input", "Question?")
        with (
            patch.object(side, "query", return_value=("OK", {})) as query,
            patch.object(chief, "mode", return_value="active"),
        ):
            chief.brief(chief.claim())
            chief.ask("What changed?", "example")
            chief.ask("What changed?", None)
            first, second, general = [call.args[2] for call in query.call_args_list]
        for prompt in (first, second, general):
            self.assertIn("Run tests.", prompt)
            self.assertNotIn("simulator", prompt)
        self.assertNotIn("Work offline.", general)
        (self.root / "AGENTS.md").write_text("Use local tools.")
        self.assertIsNone(delegation.instructions(self.root, has_options=True))
        policy = self.path.with_name("chief.md")
        policy.write_text("Run the formatter.")
        policy.chmod(0o600)
        files = delegation.instructions(self.root, has_options=True)
        assert files
        self.assertEqual(files["rules.toml"], "Check the diff.\nRun tests.\nWork offline.")
        self.assertIn(files["rules.toml"], first)
        self.assertIn(files["rules.toml"], second)
        self.assertNotIn("Run tests.", files["chief.md"])
        self.assertNotIn("Run the formatter.", rules.launch_prompt("example", "agy", TASK))

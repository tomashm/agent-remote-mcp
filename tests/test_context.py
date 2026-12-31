import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from mcp.server.fastmcp.exceptions import ToolError
from test_direct import install_stubs

from agent_remote_mcp import cmux, transcripts
from agent_remote_mcp.backend import Live, Terminal
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions


class ContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(home),
                    "CLAUDE_CONFIG_DIR": str(home / ".claude"),
                    "CODEX_HOME": str(home / ".codex"),
                    "CMUX_SURFACE_ID": "server",
                },
            )
        )
        self.root = home / "example"
        self.other = home / "other"
        self.root.mkdir()
        self.other.mkdir()
        self.hub = Sessions({"example": self.root, "other": self.other}, "cmux")
        self.addCleanup(self.hub.direct.close)
        self.settings = home / ".config/agent-remote-mcp/context.toml"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text('enabled=true\nscan_kib=64\nprojects=["example"]')
        self.settings.chmod(0o600)
        self.uid = str(uuid4())
        self.path = transcripts.base_path("claude") / "folder" / f"{self.uid}.jsonl"
        self.path.parent.mkdir(parents=True)
        self.session = Live(
            "claude", self.uid, self.root, "Builder", "working", transcript=self.path
        )
        self.live = {self.session.id: (self.session, self.root)}
        self.enterContext(patch.object(self.hub, "external", return_value=(self.live, [])))
        self.sent = self.enterContext(patch.object(self.hub, "send"))
        self.server = build_server(self.hub)

    async def search(self, **args):
        response = await self.server.call_tool("project_context", {"project": "example", **args})
        assert isinstance(response, tuple)
        self.sent.assert_not_called()
        return response[1]

    def log(self, role, content, **extra):
        row = {
            "type": role,
            "timestamp": "2025-01-01T00:00:00Z",
            "cwd": str(self.root),
            "sessionId": self.uid,
            "message": {"role": role, "content": content},
            **extra,
        }
        with self.path.open("a") as f:
            print(json.dumps(row), file=f)

    async def test_project_and_control_boundaries(self):
        read_only = build_server(self.hub, read_only=True)
        self.assertNotIn("project_context", {t.name for t in await read_only.list_tools()})
        self.settings.unlink()
        for server in (build_server(self.hub), build_server(self.hub, read_only=True)):
            self.assertNotIn("project_context", {t.name for t in await server.list_tools()})
        with self.assertRaises(ToolError):
            await self.search(project="other")
        with self.assertRaises(ToolError):
            await self.search(session_id="missing")
        with self.assertRaises(ToolError):
            await self.search(before=50)
        private = self.root / "data.jsonl"
        private.write_text("private")
        self.path.symlink_to(private)
        page = await self.search()
        self.assertEqual(page["unavailable"], [self.session.id])
        self.assertNotIn("private", json.dumps(page))

    async def test_claude_dialogue_is_bounded_and_filters_hidden_content(self):
        self.log("user", "Use green", promptSource="typed")
        self.log(
            "assistant",
            [{"type": "thinking", "thinking": "private"}, {"type": "text", "text": "Using green"}],
        )
        self.log("user", "private", cwd=str(self.other))
        self.log("user", "private", sessionId=str(uuid4()))
        self.log("user", "private", isMeta=True)
        self.log("user", "private", promptSource="system")
        self.log("user", "private", isSidechain=True)
        self.log("user", [{"type": "tool_result", "content": "private"}])
        self.log("user", "x" * 1600 + "green" + "x" * 1500)
        page = await self.search(query="GREEN", limit=2)
        first, second = page["matches"]
        self.assertEqual(len(first["text"]), 400)
        self.assertIn("green", first["text"])
        self.assertTrue(first["truncated"])
        self.assertEqual(second["role"], "assistant")
        older = await self.search(**page["older"][0])
        self.assertEqual([m["text"] for m in older["matches"]], ["Use green"])
        self.assertNotIn("private", json.dumps(await self.search()))

    async def test_search_only_the_original_task_in_a_launch_prompt(self):
        self.log("user", "[Working rules]\nCheck the diff.\n\n[Task]\nUse green")
        self.log(
            "user", "Review\n\nWithin the user's scope, investigate, choose safe defaults, ..."
        )
        self.assertEqual(
            [m["text"] for m in (await self.search())["matches"]], ["Review", "Use green"]
        )

    async def test_skip_oversized_tool_rows_and_page_to_older_dialogue(self):
        self.log("user", "Earlier choice")
        self.log("user", [{"type": "tool_result", "content": "X" * 140000}])
        self.log("user", "New choice")
        page = await self.search()
        self.assertEqual([m["text"] for m in page["matches"]], ["New choice"])
        for _ in range(4):
            page = await self.search(**page["older"][0])
            if page["matches"]:
                break
        self.assertEqual([m["text"] for m in page["matches"]], ["Earlier choice"])

    async def test_codex_only_returns_bound_mail_and_user_facing_messages(self):
        path = transcripts.base_path("codex") / f"rollout-demo-{self.uid}.jsonl"
        path.parent.mkdir(parents=True)
        message_id = str(uuid4())
        session = replace(
            self.session,
            agent="codex",
            transcript=path,
            terminal=Terminal("cmux", "tab", "work", True),
        )
        self.live.clear()
        self.live[session.id] = (session, self.root)
        rows = [{"type": "session_meta", "payload": {"id": self.uid, "cwd": str(self.root)}}]
        for role, text in (
            ("user", "Use text"),
            ("developer", "private"),
            ("user", "<environment_context>private"),
            ("developer", f"[cmux agent message] from source\nMessage id: {message_id}\nprivate"),
            ("assistant", "Done"),
        ):
            rows.append(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": role,
                        "content": [
                            {
                                "type": "output_text" if role == "assistant" else "input_text",
                                "text": text,
                            }
                        ],
                    },
                }
            )
        path.write_text("\n".join(map(json.dumps, rows)))
        original = {
            "id": message_id,
            "sender_surface_id": "server",
            "recipient_surface_id": "tab",
            "state": "delivered",
            "body": "Use JSON",
        }
        with patch.object(cmux, "inbox", return_value=[original]):
            page = await self.search()
            self.assertEqual([m["text"] for m in page["matches"]], ["Done", "Use JSON", "Use text"])
            original["sender_surface_id"] = "wrong"
            self.assertFalse((await self.search(query="JSON"))["matches"])
        rows[0]["payload"]["cwd"] = str(self.other)
        path.write_text("\n".join(map(json.dumps, rows)))
        self.assertEqual((await self.search())["unavailable"], [session.id])

    async def test_herdr_uses_own_agent_log_without_screen_scraping(self):
        path = (
            transcripts.base_path("agy") / self.uid / ".system_generated/logs/transcript_full.jsonl"
        )
        path.parent.mkdir(parents=True)
        rows = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Use JSON"},
            {"type": "GENERIC", "source": "MODEL", "content": "private"},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Done"},
        ]
        path.write_text("\n".join(map(json.dumps, rows)))
        session = replace(
            self.session,
            agent="agy",
            transcript=None,
            terminal=Terminal("herdr", "pane", "work", True),
        )
        self.live.clear()
        self.live[session.id] = (session, self.root)
        self.assertEqual(
            [m["text"] for m in (await self.search())["matches"]], ["Done", "Use JSON"]
        )

    async def test_managed_job_includes_original_prompt(self):
        with patch.dict(os.environ, install_stubs(self.root)):
            job = self.hub.direct.spawn(self.root, "codex", "report")
            result = await self.search(session_id=job["id"], query="report")
            self.assertIn("report", [m["text"] for m in result["matches"]])

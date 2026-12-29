import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch

from agent_remote_mcp.backend import Agent
from agent_remote_mcp.config import load_spawn_args
from agent_remote_mcp.direct import Direct, result

AGENTS: tuple[Agent, ...] = ("claude", "codex", "agy")
# Each fixture accepts one CLI protocol. The only executable on PATH is a fixture.
STUB = r"""
import json, os, sys, time
from pathlib import Path

agent = Path(sys.argv[0]).name
args = sys.argv[1:]
uid = "00000000-0000-4000-8000-000000000001"
if agent == "claude" and args == ["agents", "--json"]:
    print("[]")
    sys.exit(0)
assert os.environ.get("AGENT_REMOTE_MANAGED") == "1"
assert not any(k.startswith(("GIT_", "HERDR_", "CMUX_")) for k in os.environ)
assert Path.cwd() == Path(os.environ["PROJECT"])
prompt = sys.stdin.read()
if agent == "agy":
    event = json.loads(prompt)
    assert event["event"] == "user"
    prompt = event["message"]["content"]
base = {"claude": ["-p", "--output-format", "json"], "codex": ["exec", "--json"],
        "agy": ["--input-format", "stream-json", "--output-format", "stream-json"]}[agent]
base.extend(json.loads(os.environ.get("TEST_SPAWN_ARGS", "{}")).get(agent, []))
flag = {"claude": "--resume", "codex": "resume", "agy": "--conversation"}[agent]
if agent == "codex":
    assert args.pop() == "-"
assert args == base or args == base + [flag, uid], args
answer = ("continued " if args != base else "first ") + prompt
if "TEST_OBSERVATIONS" in os.environ:
    assert "private task" not in prompt
    answer = json.loads(os.environ["TEST_OBSERVATIONS"])[agent]
    if answer == "hang":
        time.sleep(30)
    if answer == "exit":
        sys.exit(2)
if prompt == "busy":
    Path("fixture.pid").write_text(str(os.getpid()))
    time.sleep(30)
if prompt == "bad":
    print("malformed private data")
    sys.exit(0)
if prompt == "silent":
    sys.exit(3)
if prompt == "changed":
    uid = "00000000-0000-4000-8000-000000000002"
fail = prompt == "error"

def event(**kwargs):
    print(json.dumps(kwargs))

if agent == "claude":
    event(session_id=uid, result=answer, is_error=fail)
elif agent == "codex":
    event(type="thread.started", thread_id=uid)
    event(type="item.completed", item={"type":"command_execution","text":"internal"})
    event(type="item.completed", item={"type":"agent_message","text":answer})
    event(type="turn.failed" if fail else "turn.completed")
else:
    event(event="tool", contents="internal")
    event(event="result", result={"status":"ERROR" if fail else "SUCCESS",
                                 "response":answer, "conversation_id":uid})
"""


def install_stubs(root: Path) -> dict[str, str]:
    tools = root / "bin"
    tools.mkdir()
    for name in AGENTS:
        program = tools / name
        program.write_text(f"#!{sys.executable}\n" + STUB)
        program.chmod(0o700)
    return {"PATH": str(tools), "PROJECT": str(root), "HOME": str(root)}


class NativeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = install_stubs(self.root)
        self.enterContext(
            patch.dict(os.environ, {**env, "CMUX_SURFACE_ID": "host", "HERDR_ENV": "1"})
        )
        self.cli = Direct({self.root.name: self.root})
        self.addCleanup(self.cli.close)

    def test_one_shot_process_exits_and_only_its_report_expires_by_default(self):
        self.cli.one_shot_minutes = 1
        other = self.cli.spawn(self.root, "claude", "regular")["id"]
        self.finished(other)
        for agent in AGENTS:
            sid = self.cli.spawn(self.root, agent, "inspect", one_shot=True)["id"]
            row = self.finished(sid)
            self.assertEqual(row["replies"][0]["text"], "first inspect")
            self.assertTrue(row["one_shot"])
            self.assertFalse(row["can_send"] or row["can_interrupt"])
            self.assertIsNone(self.cli.jobs[sid].process)
            with self.assertRaisesRegex(ValueError, "one-shot"):
                self.cli.send(sid, "continue")
            with patch(
                "agent_remote_mcp.direct.time.monotonic", return_value=time.monotonic() + 61
            ):
                self.assertFalse(self.cli.owns(sid))
                self.assertTrue(self.cli.owns(other))
        self.cli.idle_minutes = 1
        busy = self.cli.spawn(self.root, "codex", "busy", one_shot=True)["id"]
        with patch("agent_remote_mcp.direct.time.monotonic", return_value=time.monotonic() + 3600):
            self.assertFalse(self.cli.owns(other))
            self.assertTrue(self.cli.owns(busy))

    def finished(self, sid):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            result = self.cli.read(sid, 5, False, None)
            if result["state"] != "working":
                return result
            time.sleep(0.01)
        self.fail("CLI stand-in did not finish")

    def test_inspection_skips_missing_and_unusable_clis_under_one_handle(self):
        (self.root / "bin/claude").unlink()
        self.cli.spawn_args = {"agy": ("--extra",), "codex": ("--extra",)}
        self.cli.context_projects.add(self.root.name)
        for failure in ("exit", "UNAVAILABLE", "private text"):
            responses = json.dumps({"codex": failure, "agy": "LOGIN"})
            with self.subTest(failure=failure), patch.dict(os.environ, TEST_OBSERVATIONS=responses):
                job = self.cli.inspect_screen(self.root, AGENTS, "inspect")
                self.assertEqual(job["attempts"], ["claude unavailable", "codex started"])
                details = self.finished(job["id"])
                self.assertEqual(details["state"], "idle")
                self.assertTrue(details["one_shot"])
                self.assertEqual(details["agent"], "agy")
                self.assertEqual(
                    details["helper_attempts"],
                    ["claude unavailable", "codex unavailable", "agy reported"],
                )
                self.assertIn("sign in", details["replies"][0]["text"])
                self.assertNotIn("private text", json.dumps(details))
                self.assertNotIn("inspect", str(self.cli.conversations(self.root, job["id"])))

    def test_inspection_timeout_falls_through_but_interrupt_stops_the_chain(self):
        responses = json.dumps({"claude": "hang", "codex": "IDLE"})
        with (
            patch.dict(os.environ, TEST_OBSERVATIONS=responses),
            patch("agent_remote_mcp.direct.INSPECTION_TIMEOUT", 1),
        ):
            sid = self.cli.inspect_screen(self.root, AGENTS, "test")["id"]
            row = self.finished(sid)
            self.assertEqual(row["helper_attempts"], ["claude unavailable", "codex reported"])
            sid = self.cli.inspect_screen(self.root, AGENTS, "test")["id"]
            self.cli.interrupt(sid)
            self.assertEqual(self.finished(sid)["state"], "interrupted")
            self.assertEqual(self.cli.jobs[sid].agent, "claude")

    def test_inspection_stops_after_last_configured_agent(self):
        with patch.dict(os.environ, TEST_OBSERVATIONS='{"codex":"private text","agy":"IDLE"}'):
            sid = self.cli.inspect_screen(self.root, ("codex",), "test")["id"]
            row = self.finished(sid)
            self.assertEqual(row["state"], "failed")
            self.assertEqual(row["helper_attempts"], ["codex unavailable"])
            self.assertNotIn("private text", json.dumps(row))
            self.assertFalse(row["replies"])

    def test_start_and_resume_exact_native_conversations(self):
        for agent in AGENTS:
            with self.subTest(agent=agent):
                text = "--flag\n'quoted'\n$(touch bad) 💬"
                launch = self.cli.spawn(self.root, agent, text)
                sid = launch["launch_id"]
                self.assertEqual(launch["id"], sid)
                self.assertEqual(launch["state"], "working")
                self.assertEqual(self.finished(sid)["state"], "idle")
                self.assertTrue(self.finished(sid)["can_send"])
                self.cli.send(sid, "again")
                replies = self.finished(sid)["replies"]
                self.assertEqual([r["text"] for r in replies], ["first " + text, "continued again"])
                self.assertFalse((self.root / "bad").exists())
                with self.assertRaises(ValueError):
                    self.cli.interrupt(sid)

    def test_claude_event_array_returns_only_the_final_result(self):
        event = {"type": "result", "session_id": "sample-id", "result": "done", "is_error": False}
        internal = {"type": "assistant", "session_id": "other", "result": "internal"}
        stream = BytesIO(json.dumps([internal, event, {"type": "rate_limit_event"}]).encode())
        self.assertEqual(result("claude", stream), ("sample-id", "done"))
        for events in ([], [internal], [event, {**event, "is_error": True}]):
            with self.subTest(events=events), self.assertRaises(ValueError):
                result("claude", BytesIO(json.dumps(events).encode()))

    def test_spawn_settings_are_optional_private_and_per_agent(self):
        self.assertEqual(load_spawn_args(), {})
        path = self.root / ".config/agent-remote-mcp/spawn.toml"
        path.parent.mkdir(parents=True)
        path.write_text(
            '[claude]\nextra_args = ["--model", "private-value"]\n'
            '[codex]\nskip_permissions = true\nextra_args = ["-c", "key=42"]\n'
        )
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            load_spawn_args()
        path.chmod(0o600)
        with redirect_stderr(StringIO()) as log:
            flags = load_spawn_args()
        self.assertEqual(
            flags,
            {
                "claude": ("--model", "private-value"),
                "codex": ("-c", "key=42", "--dangerously-bypass-approvals-and-sandbox"),
            },
        )
        self.assertIn("codex", log.getvalue())
        self.assertNotIn("private-value", log.getvalue())
        other = path.rename(self.root / "other")
        path.symlink_to(other)
        with self.assertRaises(OSError):
            load_spawn_args()

    def test_invalid_spawn_settings_fail_closed_without_logging_values(self):
        path = self.root / ".config/agent-remote-mcp/spawn.toml"
        path.parent.mkdir(parents=True)
        path.touch(mode=0o600)
        for data in [
            "[typo]\nskip_permissions = true",
            "[agy]\nskip_permission = true",
            '[claude]\nskip_permissions = "true"',
            '[codex]\nextra_args = "--model private-value"',
            '[codex]\nextra_args = ["--cd=private-value"]',
            '[claude]\nextra_args = ["--resume", "private-value"]',
            '[agy]\nextra_args = ["--input-format", "private-value"]',
            '[agy]\nextra_args = ["--prompt-interactive=private-value"]',
            '[agy]\nextra_args = ["-i", "private-value"]',
            '[agy]\nextra_args = ["private-value"]',
            '[claude]\nextra_args = ["--model", "\\u0000"]',
        ]:
            with self.subTest(data=data):
                path.write_text(data)
                with self.assertRaises(ValueError) as error:
                    load_spawn_args()
                self.assertNotIn("private-value", str(error.exception))

    def test_errors_and_mismatched_conversation_fail_closed(self):
        for agent in AGENTS:
            for task in ["error", "bad", "silent"]:
                with self.subTest(agent=agent, task=task):
                    sid = self.cli.spawn(self.root, agent, task)["id"]
                    result = self.finished(sid)
                    self.assertEqual(result["state"], "failed")
                    self.assertNotIn("private", result["error"])
                    self.assertFalse(result["can_send"])
                    with self.assertRaises(ValueError):
                        self.cli.send(sid, "retry")
            sid = self.cli.spawn(self.root, agent, "ok")["id"]
            self.finished(sid)
            self.cli.send(sid, "changed")
            self.assertEqual(self.finished(sid)["state"], "failed")
            self.assertEqual(len(self.finished(sid)["replies"]), 1)

    def test_interrupt_and_shutdown_reap_processes(self):
        sid = self.cli.spawn(self.root, "agy", "busy")["id"]
        process = self.cli.jobs[sid].process
        assert process
        with self.assertRaises(ValueError):
            self.cli.send(sid, "race")
        self.cli.interrupt(sid)
        self.assertIsNotNone(process.poll())
        self.assertEqual(self.finished(sid)["state"], "interrupted")
        self.assertFalse(self.finished(sid)["can_send"])
        sid = self.cli.spawn(self.root, "claude", "ok")["id"]
        self.finished(sid)
        self.cli.send(sid, "busy")
        self.cli.interrupt(sid)
        self.cli.send(sid, "one more")
        self.assertEqual(self.finished(sid)["replies"][-1]["text"], "continued one more")
        sid = self.cli.spawn(self.root, "codex", "busy")["id"]
        process = self.cli.jobs[sid].process
        assert process
        self.cli.close()
        self.assertIsNotNone(process.poll())
        self.assertFalse(self.cli.owns(sid))
        with self.assertRaises(ValueError):
            self.cli.spawn(self.root, "claude", "during shutdown")

    def test_replies_and_previews_are_bounded(self):
        sid = self.cli.spawn(self.root, "codex", "first")["id"]
        self.finished(sid)
        for _ in range(5):
            self.cli.send(sid, "x" * 8000)
            details = self.finished(sid)
        self.assertEqual(len(details["replies"]), 5)
        self.assertEqual(len(details["replies"][0]["text"]), 3000)
        self.assertTrue(details["replies"][0]["truncated"])
        self.assertNotIn("latest", self.cli.list_sessions(False)[0])
        self.assertEqual(len(self.cli.list_sessions(True)[0]["latest"]["text"]), 220)

    def test_missing_cli_and_unconfigured_project(self):
        with patch.dict(os.environ, {"PATH": str(self.root)}), self.assertRaises(ValueError):
            self.cli.spawn(self.root, "codex", "hello")
        with self.assertRaises(ValueError):
            self.cli.spawn(self.root.parent, "codex", "hello")
        self.assertEqual(self.cli.list_sessions(False), [])

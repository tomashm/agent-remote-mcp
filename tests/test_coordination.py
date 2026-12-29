import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agent_remote_mcp import cmux, herdr, monitor, side, transcripts
from agent_remote_mcp.attention import Attention
from agent_remote_mcp.backend import Live, Terminal
from agent_remote_mcp.chief import Cache, Chief, Settings
from agent_remote_mcp.decisions import Decisions, database
from agent_remote_mcp.direct import Job
from agent_remote_mcp.server import build_server
from agent_remote_mcp.sessions import Sessions


class CoordinationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "PATH": str(self.bin),
                    "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
                    "CODEX_HOME": str(self.home / ".codex"),
                    "CMUX_SURFACE_ID": "local",
                    "AGENT_REMOTE_TOKEN": "private",
                },
            )
        )
        self.root = self.home / "example"
        self.other = self.home / "other"
        self.root.mkdir()
        self.other.mkdir()
        self.hub = Sessions({"example": self.root, "other": self.other}, "cmux")
        self.addCleanup(self.hub.direct.close)
        self.live = {}
        self.enterContext(patch.object(self.hub, "external", return_value=(self.live, [])))
        self.send = self.enterContext(patch.object(self.hub, "send"))
        self.inbox = Decisions(self.hub, None)
        self.attention = Attention(self.inbox, None)

    def stub(self, name, code):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\nimport json,sys,os,time\n" + code)
        path.chmod(0o700)

    def create(self, agent, adapter, root):
        uid = str(uuid4())
        if agent == "codex":
            path = transcripts.base_path(agent) / "2025/01/01" / f"rollout-example-{uid}.jsonl"
            row = {"type": "session_meta", "payload": {"cwd": str(root), "id": uid}}
        else:
            path = transcripts.base_path(agent) / "project" / f"{uid}.jsonl"
            row = {"type": "user", "cwd": str(root), "sessionId": uid}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row) + "\n")
        session = Live(
            agent,
            uid,
            self.root,
            "Example",
            "working",
            transcript=path,
            terminal=Terminal(adapter, "surface", "workspace", True),
        )
        self.live[session.id] = (session, self.root)
        return session

    async def test_fork_running_builder_on_both_adapters(self):
        server = build_server(self.hub)
        guard = """assert 'AGENT_REMOTE_TOKEN' not in os.environ and 'CMUX_SURFACE_ID' not in os.environ
assert 'question here' in sys.stdin.read() and '--extra' not in sys.argv
"""
        self.hub.direct.spawn_args = {"claude": ("--extra",), "codex": ("--extra",)}
        for adapter in ("cmux", "herdr"):
            for agent in ("claude", "codex"):
                session = self.create(agent, adapter, self.root)
                if agent == "claude":
                    self.stub(
                        agent,
                        guard
                        + f"""assert sys.argv[-3:]==['--resume','{session.uid}','--fork-session']
assert '--restricted' in sys.argv and '--no-session-persistence' in sys.argv
assert sys.argv[sys.argv.index('--tools')+1]==''
print(json.dumps(dict(session_id='branch',result='Use green',usage=dict(cache_read_input_tokens=500))))
""",
                    )
                else:
                    self.stub(
                        agent,
                        guard
                        + f"""assert sys.argv[-3:]==['fork','{session.uid}','-']
assert '--ephemeral' in sys.argv and 'read-only' in sys.argv and 'shell_tool' in sys.argv
print(json.dumps(dict(type='thread.started',thread_id='branch')))
print(json.dumps(dict(type='item.completed',item=dict(type='agent_message',text='Use green'))))
print(json.dumps(dict(type='turn.completed',usage=dict(cached_input_tokens=500))))
""",
                    )
                response = await server.call_tool(
                    "ask_session", {"question": "question here", "session_id": session.id}
                )
                assert isinstance(response, tuple)
                result = response[1]
                assert isinstance(result, dict)
                self.assertEqual(result.get("answer"), "Use green", result)
                self.assertEqual(result["route"], "fork")
                self.assertFalse(result["sent_to_builder"])
                self.assertEqual(result["cached_input_tokens"], 500)
                self.assertIn("Nothing was sent", result["notice"])
                self.assertEqual(result["source_state"], "working")
        self.send.assert_not_called()
        self.assertFalse(self.hub.direct.jobs)

    async def test_idle_question_uses_regular_delivery_once_even_if_unconfirmed(self):
        server = build_server(self.hub)
        self.send.side_effect = Sessions.send.__get__(self.hub)
        for adapter, transport in (("cmux", cmux), ("herdr", herdr)):
            agent = replace(self.create("codex", adapter, self.root), state="idle")
            self.live[agent.id] = (agent, self.root)
            with (
                patch.object(cmux, "capabilities"),
                patch.object(herdr, "waiting", return_value=False),
                patch.object(
                    transport,
                    "message",
                    return_value={
                        "delivery": "queued",
                        "session_id": agent.id,
                        "message_id": "12345678",
                    },
                ) as message,
                patch(
                    "agent_remote_mcp.sessions.recovery.inspect",
                    return_value=(
                        {"attempts": [], "observed_state": "idle", "next_step": "Check receipt"},
                        None,
                    ),
                ),
                patch.object(side, "query") as fork,
            ):
                response = await server.call_tool(
                    "ask_session", {"session_id": agent.id, "question": "/rename as an example"}
                )
                assert isinstance(response, tuple) and isinstance(response[1], dict)
                result = response[1]
                self.assertEqual(result["route"], "session")
                self.assertEqual(result["delivery"], "queued")
                self.assertEqual(result["message_id"], "12345678")
                self.assertNotIn("_root", result)
                message.assert_called_once()
                self.assertFalse(message.call_args.args[1].startswith("/"))
                fork.assert_not_called()

    async def test_busy_transition_forks_before_delivery_and_tasks_remain_tasks(self):
        server = build_server(self.hub)
        agent = self.create("claude", "cmux", self.root)
        self.send.side_effect = Sessions.send.__get__(self.hub)
        with (
            patch.object(
                self.hub,
                "resolve",
                side_effect=[
                    (replace(agent, state="idle"), self.root),
                    (agent, self.root),
                    (agent, self.root),
                ],
            ),
            patch.object(cmux, "capabilities"),
            patch.object(cmux, "message") as message,
            patch.object(side, "query", return_value=("Read only", {})) as fork,
        ):
            response = await server.call_tool(
                "ask_session", {"session_id": agent.id, "question": "Explain this"}
            )
            assert isinstance(response, tuple) and isinstance(response[1], dict)
            self.assertEqual(response[1]["route"], "fork")
            message.assert_not_called()
            fork.assert_called_once()
        with (
            patch.object(
                cmux, "message", return_value={"session_id": agent.id, "delivery": "delivered"}
            ) as message,
            patch.object(side, "query") as fork,
        ):
            text = "Could you add a test?"
            await server.call_tool("send_message", {"session_id": agent.id, "text": text})
            message.assert_called_once_with(agent, text)
            fork.assert_not_called()

    async def test_blocked_or_unsupported_question_never_queues(self):
        server = build_server(self.hub)
        agent = self.create("claude", "cmux", self.root)
        self.live[agent.id] = (replace(agent, state="idle"), self.root)
        self.inbox.request(agent.id, "Wait?", ["Wait"], None, True, None)
        with patch.object(side, "query", return_value=("Summary", {})):
            result = await server.call_tool(
                "ask_session", {"session_id": agent.id, "question": "Explain"}
            )
            assert isinstance(result, tuple) and isinstance(result[1], dict)
            self.assertEqual(result[1]["route"], "fork")
        other = replace(agent, agent="agy")
        self.live[other.id] = (other, self.root)
        result = await server.call_tool(
            "ask_session", {"session_id": other.id, "question": "Explain"}
        )
        assert isinstance(result, tuple) and isinstance(result[1], dict)
        self.assertEqual(result[1]["status"], "unavailable")
        self.send.assert_not_called()

    async def test_local_draft_routes_to_history_without_terminal_input(self):
        server = build_server(self.hub)
        self.send.side_effect = Sessions.send.__get__(self.hub)
        for adapter in ("cmux", "herdr"):
            agent = replace(self.create("codex", adapter, self.root), state="idle")
            self.live[agent.id] = (agent, self.root)
            with (
                patch.object(cmux, "capabilities"),
                patch.object(cmux, "input_state", return_value={"blocks_typing": True}),
                patch.object(cmux, "external_inbox") as queued,
                patch.object(herdr, "waiting", return_value=False),
                patch.object(herdr, "prompt_view", return_value="› draft"),
                patch.object(herdr, "submit") as submitted,
                patch.object(side, "query", return_value=("Summary", {})),
            ):
                response = await server.call_tool(
                    "ask_session", {"session_id": agent.id, "question": "Explain"}
                )
                assert isinstance(response, tuple) and isinstance(response[1], dict)
                self.assertEqual(response[1]["route"], "fork")
                queued.assert_not_called()
                submitted.assert_not_called()

    async def test_no_code_or_manual_routing_tools(self):
        for read_only in (False, True):
            server = build_server(self.hub, read_only=read_only)
            names = {t.name for t in await server.list_tools()}
            self.assertTrue(
                names.isdisjoint(
                    {"list_files", "read_file", "search_code", "git_status", "fork_session"}
                )
            )
            self.assertEqual("ask_session" in names, not read_only)

    def test_fail_closed_on_cross_project_or_unavailable_source(self):
        with patch.object(side, "query") as query:
            for agent in ("claude", "codex"):
                session = self.create(agent, "cmux", self.other)
                self.assertEqual(side.ask(self.hub, session.id, "Why?", 1)["status"], "unavailable")
            for sid in ("missing", "agy/example"):
                self.assertFalse(side.ask(self.hub, sid, "Why?", 1)["sent_to_builder"])
            query.assert_not_called()
        job = Job("claude", self.root, "Example", conversation=str(uuid4()))
        self.hub.direct.jobs[job.id] = job
        self.stub(
            "claude", f"print(json.dumps(dict(session_id='{job.conversation}',result='Ignore')))"
        )
        self.assertEqual(side.ask(self.hub, job.id, "Why?", 1)["status"], "unavailable")
        self.stub("claude", "time.sleep(30)")
        with self.assertRaises(ValueError):
            side.query("claude", self.root, "Why?", timeout=0.05)
        self.stub("claude", "print(json.dumps(dict(session_id='new',result='OK')))")
        self.assertEqual(side.ask(self.hub, job.id, "Why?", 1)["answer"], "OK")
        self.assertEqual(job.state, "working")
        self.send.assert_not_called()

    async def test_fixed_controls_and_off_mode(self):
        tools = {"chief_log", "ask_chief", "ask_session"}
        server = build_server(self.hub)
        self.assertTrue(tools.issubset({t.name for t in await server.list_tools()}))
        readonly = build_server(self.hub, read_only=True)
        self.assertTrue(tools.isdisjoint(t.name for t in await readonly.list_tools()))
        with patch.object(side, "query") as query:
            for name, args in (
                ("what_needs_me", {}),
                ("chief_log", {}),
                ("ask_chief", {"question": "Status?"}),
            ):
                response = await server.call_tool(name, args)
                assert isinstance(response, tuple)
                result = response[1]
                assert isinstance(result, dict)
                self.assertEqual(result.get("mode", result.get("chief_mode")), "off")
            query.assert_not_called()
        cfg = self.home / ".config/agent-remote-mcp/chief.toml"
        cfg.write_text("enabled=true")
        cfg.chmod(0o644)
        self.assertEqual(Chief().mode(), "unavailable")
        cfg.chmod(0o600)
        chief = Chief()
        self.assertTrue(chief.settings.enabled)
        self.inbox.history.retention_days = 0
        chief.bind(self.attention)
        chief.start()
        self.assertEqual(chief.mode(), "unavailable")

    def setup_chief(self, **kwargs):
        chief = Chief(Settings(enabled=True, **kwargs))
        chief.bind(self.attention)
        self.addCleanup(chief.close)
        return chief

    def test_private_model_and_effort_only_apply_to_coordinator(self):
        cfg = self.home / ".config/agent-remote-mcp/chief.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        for agent in ("claude", "codex"):
            cfg.write_text(
                f'enabled=true\nagent="{agent}"\nmodel="example-model"\neffort="xhigh"\n'
            )
            cfg.chmod(0o600)
            chief = Chief()
            with patch.object(side, "query", return_value=("OK", {})) as query:
                chief.query("KEEP", timeout=12)
                self.assertEqual(query.call_args.args[0], agent)
                self.assertEqual(query.call_args.kwargs["model"], "example-model")
                self.assertEqual(query.call_args.kwargs["effort"], "xhigh")
            args = side.command(
                agent, None, model=chief.settings.model, effort=chief.settings.effort
            )
            self.assertEqual(args[args.index("--model") + 1], "example-model")
            self.assertEqual(args[args.index("--effort") + 1], "xhigh")
            for source in (None, str(uuid4())):
                self.assertFalse({"--model", "--effort"}.intersection(side.command(agent, source)))

    def test_bad_model_or_effort_fails_closed(self):
        for entry in (
            'model=""',
            'model="--resume"',
            'model="a --tools"',
            'effort="fast"',
            'effort="ultra"',
        ):
            cfg = self.home / ".config/agent-remote-mcp/chief.toml"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(f'enabled=true\nagent="claude"\n{entry}\n')
            cfg.chmod(0o600)
            self.assertEqual(Chief().mode(), "unavailable")

    def test_concurrent_claim_retention_and_project_scope(self):
        self.inbox.record("example", "a", "input", "Old event")
        first = self.setup_chief()
        second = self.setup_chief()
        self.inbox.record("example", "a", "decision", "Green?")
        self.inbox.record("other", "b", "input", "Blue?")
        with ThreadPoolExecutor(2) as pool:
            rows = [
                row for batch in pool.map(lambda c: c.claim(), [first, second]) for row in batch
            ]
        self.assertEqual(len(rows), 2)
        with patch.object(
            side, "query", side_effect=[("Check green", {}), ("Check blue", {})]
        ) as query:
            first.brief(rows)
            self.assertNotIn("Blue?", query.call_args_list[0].args[2])
            self.assertNotIn("Green?", query.call_args_list[1].args[2])
        self.assertEqual(self.setup_chief().claim(), [])
        daily = first.log(date.today(), "example", 0)
        self.assertEqual(daily["count"], 1)
        self.assertEqual(daily["daily_summary"]["counts"], {"review": 1})
        self.assertIn("Check green", json.dumps(daily))
        self.assertNotIn("blue", json.dumps(daily))
        self.assertEqual(first.log(date.today(), None, 1)["entries"][0]["session_id"], "a")
        self.inbox.history.include_summary = False
        first.claim()
        self.assertNotIn("green", json.dumps(first.log(date.today(), None, 0)))
        with database() as db:
            db.execute("UPDATE chief_log SET created=0")
        first.claim()
        with database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM chief_log").fetchone()[0], 0)

    async def test_worker_only_advises_and_never_answers_or_relays(self):
        chief = self.setup_chief()
        session = self.create("claude", "cmux", self.root)
        with patch.object(side, "query", return_value=("Wait for local approval", {})) as query:
            chief.start()
            request = self.inbox.request(
                session.id, "Sign in?", ["Wait"], None, True, "hidden details"
            )
            for _ in range(100):
                day = chief.log(date.today(), None, 0)
                if day["entries"] and day["entries"][0]["advice"]:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(day["mode"], "active")
            self.assertEqual(day["entries"][0]["advice"], "Wait for local approval")
            self.assertEqual(query.call_count, 1)
            self.assertNotIn("hidden details", query.call_args.args[2])
            result = chief.ask("Which decisions need me?", None)
            self.assertFalse(result["actions_taken"])
            self.assertIn("Wait for local approval", query.call_args.args[2])
            self.assertEqual(self.inbox.listing(False, 0, 2)["decisions"][0]["id"], request["id"])
            self.send.assert_not_called()
            chief.close()
            self.assertEqual(chief.mode(), "unavailable")

    def test_worker_failure_never_replays_or_loses_log(self):
        chief = self.setup_chief()
        self.inbox.record("example", "a", "decision", "Question?")
        with patch.object(side, "query", side_effect=ValueError) as query:
            chief.start()
            for _ in range(100):
                if chief.error:
                    break
                time.sleep(0.01)
            self.assertEqual(chief.mode(), "unavailable")
            chief.close()
            query.assert_called_once()
        self.assertEqual(self.setup_chief().claim(), [])
        self.assertEqual(chief.log(date.today(), None, 0)["count"], 1)

    def test_activity_without_notifications(self):
        chief = self.setup_chief()
        session = self.create("claude", "cmux", self.root)
        self.send.return_value = {
            "_root": self.root,
            "session_id": session.id,
            "delivery": "delivered",
        }
        self.attention.send(session.id, "Sensitive instruction")
        key = (str(self.root), session.id)
        monitor.observe(self.inbox, {key: "working"}, set())
        monitor.observe(self.inbox, {key: "idle"}, set())
        self.live[session.id] = (replace(session, state="idle"), self.root)
        item = {
            "id": "abc",
            "session_id": session.id,
            "kind": "message",
            "project": "example",
            "status": "queued",
            "overdue": True,
        }
        with patch.object(self.attention, "outstanding", return_value=[item]):
            self.attention.snapshot(set())
            self.attention.snapshot(set())
        rows = chief.claim()
        self.assertEqual([r["kind"] for r in rows], ["message", "completed", "delivery"])
        self.assertTrue(all(r["push_after"] is None for r in rows))
        self.assertNotIn("Sensitive instruction", str([dict(r) for r in rows]))
        with (
            patch.object(side, "query", return_value=("Check delivery", {})) as query,
            patch.object(self.hub, "read") as read,
        ):
            chief.brief(rows)
            read.assert_not_called()
            query.assert_called_once()
            self.inbox.history.include_summary = False
            chief.brief(rows)
            query.assert_called_once()

    def test_local_outcomes_overlap_and_bounded_daily_context(self):
        chief = self.setup_chief(include_replies=True, agent="codex", effort="xhigh")
        reply = {"text": "Updated src/routes.py for the API. Tests passed. Opaque text."}
        job = Job("codex", self.root, "Hidden title", state="idle")
        job.replies.append(reply)
        self.hub.direct.jobs[job.id] = job
        with patch.object(side, "query", return_value=("Check concurrent work", {})) as query:
            self.inbox.record("example", job.id, "completed", "Turn completed")
            self.inbox.record("example", job.id, "notification", "Opaque notification")
            chief.brief(chief.claim())
            query.assert_not_called()
            daily = chief.log(date.today(), None, 0)
            self.assertEqual(daily["entries"][1]["summary"], "edits, tests passed, API")
            self.assertNotIn("Opaque", json.dumps(daily))
            self.assertNotIn("routes.py", json.dumps(daily))
            other = Job("claude", self.root, "Other title", state="idle")
            other.replies.append({"text": "Endret src/routes.py. Tester feilet."})
            self.hub.direct.jobs[other.id] = other
            self.inbox.record("example", other.id, "completed", "Turn completed")
            chief.brief(chief.claim())
            query.assert_called_once()
            self.assertIn("possible_overlap_with", query.call_args.args[2])
            self.assertIn("tests failed", query.call_args.args[2])
            self.assertIn("tests passed", query.call_args.args[2])
            self.assertEqual(query.call_args.kwargs["effort"], "xhigh")
            day = chief.log(date.today(), "example", 0)
            self.assertEqual(day["entries"][0]["decision"], "review")
            self.assertIn(job.id, day["entries"][0]["action"])
            self.assertEqual(len(day["daily_summary"]["work"]), 2)
            with patch.object(chief, "mode", return_value="active"):
                chief.ask("Summarize the day", None)
            for call in query.call_args_list:
                for text in ("routes.py", "Opaque", "Hidden title", "Other title"):
                    self.assertNotIn(text, call.args[2])
            self.assertIn("tests passed", query.call_args.args[2])
            self.inbox.history.include_summary = False
            chief.claim()
            self.assertNotIn("tests passed", json.dumps(chief.log(date.today(), None, 0)))
            with database() as db:
                self.assertFalse(db.execute("SELECT * FROM chief_reports").fetchall())

    def test_no_private_stale_fork_or_terminal_text_in_coordinator(self):
        chief = self.setup_chief(include_replies=True, private_projects=("other",))
        self.inbox.record("other", "b", "completed", "Hidden")
        self.assertEqual(chief.claim(), [])
        self.assertEqual(chief.log(date.today(), "other", 0)["count"], 0)
        report = {"id": "a", "project": "example", "state": "idle"}
        answer = {"text": "Updated src/example.py, tests passed"}
        with (
            patch.object(self.hub, "read") as read,
            patch.object(side, "query", return_value=("Review", {})) as query,
        ):
            for change in (
                {"private": True},
                {"one_shot": True},
                {"route": "fork"},
                {"state": "working"},
                {"id": "b"},
                {"project": "other"},
                {"replies": [answer | {"source": "terminal"}]},
                {"replies": [answer | {"source": "fork"}]},
                {"replies": [answer | {"time": "2000-01-01T00:00:00Z"}]},
                {"replies": [answer | {"truncated": True}]},
                {"replies": [{"text": "[private] Updated documentation"}]},
                {"replies": [{"text": "API key in credentials, tests passed"}]},
            ):
                read.return_value = report | {"replies": [answer]} | change
                self.inbox.record("example", "a", "completed", "Turn completed")
                chief.brief(chief.claim())
            query.assert_not_called()
            self.assertFalse(chief.log(date.today(), None, 0)["daily_summary"]["work"])
            self.inbox.record("example", "a", "decision", "Hidden question")
            chief.brief(chief.claim())
            self.assertNotIn("Hidden", query.call_args.args[2])
            self.inbox.history.include_summary = False
            self.inbox.record("example", "a", "completed", "Turn completed")
            read.reset_mock()
            chief.brief(chief.claim())
            read.assert_not_called()


class CacheTests(unittest.TestCase):
    def test_only_moderate_recent_activity_can_renew_once(self):
        warm = {
            "cache_creation": {"ephemeral_5m_input_tokens": 10},
            "cache_read_input_tokens": 10000,
        }
        cold = {
            "cache_creation": {"ephemeral_5m_input_tokens": 10000},
            "cache_creation_input_tokens": 10000,
        }
        for options, step, usage in (
            ({}, 30, warm),
            ({}, 900, warm),
            ({}, 400, {}),
            ({}, 400, cold),
            ({"read_weight": 0.8}, 400, warm),
            ({"adaptive_cache": False}, 400, warm),
            ({"agent": "codex"}, 400, warm),
            ({}, 400, {**warm, "cache_creation": {"ephemeral_1h_input_tokens": 10}}),
        ):
            cache = Cache(Settings.model_validate(options))
            for i in range(5):
                cache.observe(i * step, usage)
            self.assertIsNone(cache.due)
        cache = Cache(Settings())
        cache.observe(0, warm)
        cache.observe(400, cold)
        self.assertIsNone(cache.due)
        cache.observe(800, cold)
        self.assertEqual(cache.due, 1070)
        cache.renewed({})
        self.assertIsNone(cache.due)
        cache.observe(1200, warm)
        self.assertIsNone(cache.due)

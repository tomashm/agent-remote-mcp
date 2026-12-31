"""Durable launch receipts. Observing a helper never grants terminal control."""

import json
import os
import secrets
import signal
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from . import cmux, herdr
from .backend import Agent, Live, same_uuid, startup_prompt, timestamp, visible_prompt
from .config import private_config
from .decisions import Decisions, History, database
from .projects import checkout, get_project
from .sessions import Sessions
from .signals import decode_session


class Policy(BaseModel, extra="forbid"):
    registration_seconds: int = Field(default=90, ge=30, le=600, strict=True)
    retention_days: int = Field(default=7, ge=1, le=90, strict=True)
    interrupt_grace_seconds: int = Field(default=60, ge=0, le=600, strict=True)


def bound(row: sqlite3.Row, session: Live, root: Path) -> bool:
    tab = session.terminal
    if (
        not tab
        or row["root"] != str(root)
        or session.agent != row["agent"]
        or row["adapter"] != tab.adapter
    ):
        return False
    if tab.adapter == "cmux":
        return bool(
            row["target"]
            and row["target"].lower() == tab.target.lower()
            and row["anchor"]
            and same_uuid(row["anchor"], tab.workspace_id)
        )
    return bool(
        tab.terminal_id and row["target"] == tab.target and row["anchor"] == tab.terminal_id
    )


def participant(row: sqlite3.Row, sid: str, cwd: Path, state: str, at: float) -> None:
    root = Path(row["root"])
    if not checkout(root, cwd) or row["session"] == sid:
        return
    with database() as db:
        db.execute(
            """INSERT INTO participants(start,session,seen,state,worktree)
            VALUES(?,?,?,?,?) ON CONFLICT(start,session) DO UPDATE SET
            seen=excluded.seen,state=excluded.state,worktree=excluded.worktree WHERE seen<excluded.seen""",
            (row["id"], sid, at, state, not cwd.is_relative_to(root)),
        )


def observe_hook(sid: str, cwd: Path, state: str) -> None:
    """Inherited labels are evidence for the roster only, never a control binding."""
    parent = os.getenv("AGENT_REMOTE_SESSION_ID")
    pane = os.getenv("HERDR_PANE_ID")
    if not parent and not pane:
        return
    with database() as db:
        rows = db.execute(
            """SELECT * FROM launches WHERE session=?
            OR (adapter='herdr' AND target=?)""",
            (parent, pane),
        ).fetchall()
    if len(rows) == 1:
        participant(rows[0], sid, cwd, state, time.time())


def unresolved(agent: dict) -> bool:
    return agent["state"] not in ("idle", "ended", "interrupted", "failed")


class Missions:
    def __init__(self, backend: Sessions):
        self.backend = backend
        self.poll_attention: Callable[[], dict] | None = None
        self.inbox: Decisions | None = None
        self.handoff_check: Callable[[], None] | None = None
        self.policy = private_config("missions", Policy) or Policy()
        self.cmux_events = (private_config("attention", History) or History()).cmux_events
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name="missions")
        self.offsets: dict[int, int] = {}

    def reserve(
        self,
        project: str,
        agent: Agent,
        mission_id: str | None,
        request_id: str | None,
        deadline: str | None = None,
    ) -> tuple[str, str, float | None]:
        root = get_project(self.backend.roots, project)
        uid = secrets.token_hex(12)
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            if request_id and (
                previous := db.execute(
                    "SELECT mission,id FROM launches WHERE root=? AND request=?",
                    (str(root), request_id),
                ).fetchone()
            ):
                raise ValueError(
                    f"Already requested. Check list_missions for {previous['mission']}. Never resubmit."
                )
            if (
                mission_id
                and not db.execute(
                    "SELECT 1 FROM launches WHERE id=? AND root=? AND id=mission",
                    (mission_id, str(root)),
                ).fetchone()
            ):
                raise ValueError("Unknown mission in this project.")
            due = None
            now = time.time()
            if deadline is not None:
                if mission_id:
                    raise ValueError("Only a new mission can set a deadline.")
                try:
                    moment = datetime.fromisoformat(deadline)
                    if moment.tzinfo is None or "T" not in deadline:
                        raise ValueError
                    due = moment.timestamp()
                except (ValueError, OverflowError, OSError):
                    raise ValueError("Use an ISO 8601 deadline with T and a time zone.") from None
                if not now < due <= now + 86400 * self.policy.retention_days:
                    raise ValueError(
                        "Choose a future deadline within the configured retention period."
                    )
                db.execute("INSERT INTO deadlines(mission,due) VALUES(?,?)", (uid, due))
            elif mission_id and (
                existing := db.execute(
                    "SELECT due FROM deadlines WHERE mission=?", (mission_id,)
                ).fetchone()
            ):
                due = existing["due"]
                if (
                    due <= now
                    or db.execute(
                        "SELECT 1 FROM deadlines WHERE mission=? AND claimed IS NOT NULL",
                        (mission_id,),
                    ).fetchone()
                ):
                    raise ValueError("This mission has reached its deadline.")
            db.execute(
                """INSERT INTO launches(id,mission,root,agent,created,request,adapter,status)
                VALUES(?,?,?,?,?,?,?,'starting')""",
                (
                    uid,
                    mission_id or uid,
                    str(root),
                    agent,
                    time.time(),
                    request_id,
                    self.backend.adapter,
                ),
            )
        return uid, mission_id or uid, due

    def spawn(
        self,
        project: str,
        agent: Agent,
        task: str,
        one_shot: bool,
        mission_id: str | None,
        request_id: str | None,
        deadline: str | None = None,
        parent_session_id: str | None = None,
    ) -> dict:
        uid, mission, due = self.reserve(project, agent, mission_id, request_id, deadline)

        def bind(target: str, anchor: str) -> None:
            with database() as db:
                db.execute(
                    "UPDATE launches SET target=?,anchor=? WHERE id=?", (target, anchor, uid)
                )

        try:
            if one_shot:
                result = self.backend.direct.spawn(
                    get_project(self.backend.roots, project), agent, task, one_shot=True
                )
            else:
                family = (
                    tuple(
                        row["session"]
                        for row in self.rows(mission_id)
                        if row["status"] == "confirmed" and row["session"]
                    )
                    if mission_id
                    else ()
                )
                result = self.backend.spawn(
                    project,
                    agent,
                    task,
                    bind=bind,
                    parent_session_id=parent_session_id,
                    mission=family,
                )
        except (ValueError, OSError, TypeError, KeyError, sqlite3.Error) as exc:
            with database() as db:
                db.execute("UPDATE launches SET status='failed' WHERE id=?", (uid,))
            raise ValueError(
                f"Launch could not be confirmed. Check list_missions for {mission}. Do not restart automatically."
            ) from exc
        sid = result.get("id")
        pid = result.pop("_pid", None)
        if sid and due and not pid:
            with self.backend.direct.lock:
                job = self.backend.direct.jobs.get(sid)
                if job and job.process and not job.conversation:
                    pid = job.process.pid
        status = (
            "confirmed"
            if sid
            else "failed"
            if result.get("task_status") == "not_submitted"
            else "registering"
        )
        with database() as db:
            db.execute(
                """UPDATE launches SET session=?,pid=?,status=?,state=?,submitted=? WHERE id=?""",
                (
                    sid,
                    pid,
                    status,
                    result["state"],
                    result.get("task_status", "submitted"),
                    uid,
                ),
            )
        return {
            **result,
            "start_id": uid,
            "mission_id": mission,
            "deadline": timestamp(due) if due else None,
            "registration": status,
            "launch_id": sid or uid,
        }

    def rows(self, mission_id: str | None = None) -> list[sqlite3.Row]:
        with database() as db:
            rows = db.execute(
                "SELECT * FROM launches WHERE (? IS NULL OR mission=?) ORDER BY created",
                (mission_id, mission_id),
            ).fetchall()
        return [
            r
            for r in rows
            if (p := Path(r["root"])) == self.backend.roots.get(p.name)
            and p.is_dir()
            and p.resolve() == p
        ]

    def launch_session(self, start: str) -> str:
        """A provisional launch ID can only name its original, still-bound session."""
        with database() as db:
            row = db.execute("SELECT * FROM launches WHERE id=?", (start,)).fetchone()
        if not row or row["status"] != "confirmed" or not row["session"] or not row["target"]:
            raise ValueError("Unconfirmed launch. Check list_missions before continuing.")
        session, root = self.backend.resolve(row["session"])
        if not bound(row, session, root) or (row["pid"] and session.pid != row["pid"]):
            raise ValueError("Launch terminal changed. Refresh list_missions.")
        return session.id

    def observe(self, rows: list[sqlite3.Row]) -> None:
        """Read the multiplexer's passive feed, including background agents on one surface."""
        surfaces = {
            (r["target"].lower(), r["anchor"]): r
            for r in rows
            if r["adapter"] == "cmux" and r["target"]
        }
        if not surfaces or not self.cmux_events:
            return
        changes = {}
        for name in ("events.jsonl.1", "events.jsonl"):
            path = Path.home() / ".cmuxterm" / name
            if not path.is_file() or path.is_symlink():
                continue
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
                    continue
                offset = self.offsets.get(info.st_ino, 0)
                stream.seek(offset if offset <= info.st_size else 0)
                while line := stream.readline():
                    if not line.endswith(b"\n"):
                        break
                    if b'"agent.hook.' not in line:
                        continue
                    try:
                        event = json.loads(line)
                        row = surfaces.get(
                            (event["surface_id"].lower(), event["workspace_id"].lower())
                        )
                        data = event["payload"]
                        if not row or data.get("phase") != "received":
                            continue
                        at = datetime.fromisoformat(event["occurred_at"]).timestamp()
                        if not row["created"] <= at <= time.time() + 5:
                            continue
                        sid = decode_session(data["session_id"])
                        cwd = Path(data["cwd"])
                        state = {
                            "Stop": "idle",
                            "SessionEnd": "ended",
                            "PermissionRequest": "needs_input",
                            "Interrupt": "interrupted",
                        }.get(data["hook_event_name"], "working")
                        changes[row["id"], sid] = (row, at, cwd, state)
                    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                        continue
                self.offsets[info.st_ino] = stream.tell() - (len(line) if line else 0)
        for (_, sid), (row, at, cwd, state) in changes.items():
            participant(row, sid, cwd, state, at)

    def refresh(self) -> None:
        with self.lock:
            rows = self.rows()
            if not rows:
                return
            before = self.offsets.copy()
            try:
                self.observe(rows)
            except (OSError, sqlite3.Error):
                self.offsets = before
                print("Incomplete mission observations. Will retry.", file=sys.stderr)
            pending = [
                r
                for r in rows
                if r["status"] in ("starting", "registering")
                or (
                    r["status"] == "failed"
                    and r["submitted"] == "unconfirmed"
                    and r["agent"] == "codex"
                    and r["adapter"] == "cmux"
                    and r["target"]
                    and not r["session"]
                )
            ]
            live = self.backend.external()[0] if any(r["target"] for r in pending) else {}
            with database() as db:
                cutoff = time.time() - 86400 * self.policy.retention_days
                if rows[0]["created"] < cutoff:
                    for mission in {r["mission"] for r in rows}:
                        if db.execute(
                            "SELECT 1 FROM deadlines WHERE mission=? AND (checked IS NULL OR checked>=?)",
                            (mission, cutoff),
                        ).fetchone():
                            continue
                        if not db.execute(
                            "SELECT 1 FROM launches WHERE mission=? AND created>=?",
                            (mission, cutoff),
                        ).fetchone():
                            db.execute(
                                "DELETE FROM participants WHERE start IN (SELECT id FROM launches WHERE mission=?)",
                                (mission,),
                            )
                            db.execute("DELETE FROM launches WHERE mission=?", (mission,))
                            db.execute("DELETE FROM deadlines WHERE mission=?", (mission,))
                for row in pending:
                    matches = [s for s, root in live.values() if bound(row, s, root)]
                    if row["status"] in ("registering", "failed") and len(matches) == 1:
                        agent = matches[0]
                        started = agent.codex_started
                        # A timed-out launch needs independent evidence of the original
                        # turn. Never promote a participant based on a shared tab alone.
                        if (
                            started is not None
                            and agent.pid
                            and row["created"]
                            <= started
                            <= row["created"] + self.policy.registration_seconds
                        ):
                            submitted = "submitted"
                        elif started is None and row["status"] == "registering":
                            submitted = row["submitted"]
                        else:
                            submitted = None
                        if (
                            submitted
                            and db.execute(
                                """UPDATE launches SET status='confirmed',session=?,state=?,pid=?,submitted=?
                            WHERE id=? AND status=? AND session IS NULL""",
                                (
                                    agent.id,
                                    agent.state,
                                    agent.pid,
                                    submitted,
                                    row["id"],
                                    row["status"],
                                ),
                            ).rowcount
                        ):
                            db.execute("DELETE FROM followups WHERE id=?", (row["id"],))
                            continue
                    if (
                        row["status"] != "failed"
                        and time.time() - row["created"] >= self.policy.registration_seconds
                    ):
                        db.execute(
                            """UPDATE launches SET status='failed' WHERE id=? AND status IN ('starting','registering')""",
                            (row["id"],),
                        )
                        db.execute(
                            "UPDATE followups SET status='failed',waiting_for='Registration failed. Check the original terminal before retrying.' WHERE id=?",
                            (row["id"],),
                        )

    def request_interrupt(self, r: sqlite3.Row, until: float) -> str:
        sid = r["session"]
        root = Path(r["root"])
        if time.time() >= until:
            return "outside_grace"
        if r["status"] != "confirmed" or not sid or r["submitted"] != "submitted":
            return "unconfirmed"
        if not self.inbox or (root.name, sid) in self.inbox.feed.current():
            return "permission_or_unknown"
        with database() as db:
            if db.execute(
                """SELECT 1 FROM participants WHERE start=? AND session<>?
                AND state NOT IN ('idle','ended','interrupted')""",
                (r["id"], sid),
            ).fetchone():
                return "shared"
        if not r["target"]:
            direct = self.backend.direct
            with direct.lock:
                job = direct.jobs.get(sid)
                if not job or job.root != root or job.agent != r["agent"]:
                    return "unverified"
                if job.state != "working":
                    return "inactive"
                process = job.process
                if (
                    job.conversation
                    or not process
                    or process.pid != r["pid"]
                    or process.poll() is not None
                ):
                    return "unverified"
                if time.time() >= until:
                    return "outside_grace"
                process.send_signal(signal.SIGINT)
                return "requested"
        with self.backend._command_lock:
            live, _ = self.backend.external()
            if sid not in live or not bound(r, *live[sid]):
                return "unverified"
            session = live[sid][0]
            tab = session.terminal
            if not tab or tab.own or tab.recovered or not session.can_interrupt:
                return "inactive_or_blocked"
            if any(
                other.id != sid and other.terminal and other.terminal.target == tab.target
                for other, _ in live.values()
            ):
                return "shared"
            if tab.adapter == "cmux":
                if (
                    not r["pid"]
                    or session.pid != r["pid"]
                    or cmux.foreground_pid(tab.tty, session.agent) != r["pid"]
                    or not same_uuid(cmux.input_state(session).get("workspace_id"), r["anchor"])
                ):
                    return "unverified"
                if time.time() >= until:
                    return "outside_grace"
                cmux.interrupt(session)
            else:
                view = herdr.prompt_view(session)
                if startup_prompt(view) or visible_prompt(session.agent, view) != "":
                    return "blocked_or_draft"
                current = herdr.command("agent", "get", tab.target)["agent"]
                if (
                    current.get("pane_id") != tab.target
                    or current.get("terminal_id") != tab.terminal_id
                    or herdr.conversation_id(current) != session.uid
                    or current.get("agent_status") != "working"
                    or not herdr.interactive(current)
                ):
                    return "unverified"
                if time.time() >= until:
                    return "outside_grace"
                herdr.command("agent", "send-keys", tab.target, "esc")
        return "requested"

    def check_deadlines(self) -> None:
        """Only the control worker can claim work. Commit before any external effect."""
        now = time.time()
        with database() as db:
            due = db.execute(
                "SELECT * FROM deadlines WHERE due<=? AND checked IS NULL ORDER BY due", (now,)
            ).fetchall()
        for item in due:
            mission = item["mission"]
            rows = self.rows(mission)
            if not rows or self.stopped.is_set():
                continue
            if item["claimed"] is None:
                with database() as db:
                    if not db.execute(
                        "UPDATE deadlines SET claimed=? WHERE mission=? AND claimed IS NULL",
                        (now, mission),
                    ).rowcount:
                        continue
                attempts = {}
                for r in rows:
                    try:
                        attempts[r["id"]] = self.request_interrupt(
                            r, item["due"] + self.policy.interrupt_grace_seconds
                        )
                    except (
                        OSError,
                        ValueError,
                        KeyError,
                        TypeError,
                        AttributeError,
                        sqlite3.Error,
                    ):
                        attempts[r["id"]] = "unconfirmed"
                with database() as db:
                    db.execute(
                        "UPDATE deadlines SET attempts=? WHERE mission=?",
                        (json.dumps(attempts), mission),
                    )
                continue
            # After a crash, verify outstanding work without repeating a signal.
            if now - item["claimed"] < (3 if item["attempts"] else 60):
                continue
            report = self.listing(mission)["missions"][0]["agents"]
            remaining = sum(unresolved(agent) for agent in report)
            summary = f"Deadline reached. {remaining} agents still active or unverified. Check list_missions."
            alerts = self.inbox.notifications if self.inbox else None
            notify = bool(
                alerts and (alerts.config.failure_alerts or alerts.config.notify_on_attention)
            )
            reason = "all_inactive" if not remaining else "dispatching" if notify else "disabled"
            with database() as db:
                if not db.execute(
                    "UPDATE deadlines SET checked=?, report=?, alert=? WHERE mission=? AND checked IS NULL",
                    (now, json.dumps(report), reason, mission),
                ).rowcount:
                    continue
                if self.inbox:
                    self.inbox.event(
                        db, rows[0]["root"], rows[0]["session"] or mission, "deadline", summary
                    )
            if reason == "dispatching" and alerts:
                reason = "sent" if alerts.broadcast("Mission deadline", summary) else "failed"
                with database() as db:
                    db.execute("UPDATE deadlines SET alert=? WHERE mission=?", (reason, mission))
            print(
                f"{timestamp()} deadline {mission} alert={reason} outstanding={remaining}",
                file=sys.stderr,
                flush=True,
            )

    def overdue(self) -> list[dict]:
        with database() as db:
            due = db.execute(
                "SELECT * FROM deadlines WHERE checked IS NOT NULL ORDER BY due"
            ).fetchall()
        pending = {
            item["mission"]: item
            for item in due
            if any(map(unresolved, json.loads(item["report"])))
        }
        if not pending:
            return []
        result = []
        for current in self.listing(None)["missions"]:
            mission = current["mission_id"]
            if mission not in pending:
                continue
            item = pending[mission]
            agents = [a for a in current["agents"] if unresolved(a)]
            if agents:
                result.append(
                    {
                        "kind": "deadline",
                        "mission_id": mission,
                        "project": current["project"],
                        "session_id": agents[0]["session_id"],
                        "deadline": timestamp(item["due"]),
                        "remaining": agents,
                        "notification": item["alert"],
                        "next": "Check active or unverified agents. Never restart automatically.",
                    }
                )
        return result

    def listing(self, mission_id: str | None) -> dict:
        self.refresh()
        rows = self.rows(mission_id)
        if mission_id and not rows:
            raise ValueError("Unknown mission in the selected projects.")
        live, warnings = self.backend.external() if rows else ({}, [])
        direct = {j["id"]: j for j in self.backend.direct.list_sessions(False)}
        missions = {}
        with database() as db:
            for r in rows:
                entry = missions.setdefault(
                    r["mission"],
                    {"mission_id": r["mission"], "project": Path(r["root"]).name, "agents": []},
                )
                sid = r["session"]
                state = "unknown"
                if sid in direct and direct[sid]["project"] == Path(r["root"]).name:
                    state = direct[sid]["state"]
                elif sid in live and bound(r, *live[sid]):
                    state = live[sid][0].state
                entry["agents"].append(
                    {
                        "start_id": r["id"],
                        "session_id": sid,
                        "agent": r["agent"],
                        "state": state,
                        "created_at": timestamp(r["created"]),
                        "registration": r["status"],
                        "task_status": r["submitted"],
                        "next": "Verify in the original terminal. Never replay."
                        if r["status"] != "confirmed"
                        else "Check read_session.",
                    }
                )
                for helper in db.execute(
                    "SELECT * FROM participants WHERE start=? AND session IS NOT ?", (r["id"], sid)
                ):
                    entry["agents"].append(
                        {
                            "parent_start": r["id"],
                            "session_id": helper["session"],
                            "state": helper["state"],
                            "last_seen": timestamp(helper["seen"]),
                            "worktree": bool(helper["worktree"]),
                            "observation_only": True,
                        }
                    )
            for mid, entry in missions.items():
                if row := db.execute("SELECT * FROM deadlines WHERE mission=?", (mid,)).fetchone():
                    entry["deadline"] = timestamp(row["due"])
                    entry["deadline_check"] = {
                        "claimed_at": timestamp(row["claimed"]) if row["claimed"] else None,
                        "interrupts": json.loads(row["attempts"] or "{}"),
                        "checked_at": timestamp(row["checked"]) if row["checked"] else None,
                        "agents_at_check": json.loads(row["report"] or "[]"),
                        "notification": row["alert"],
                    }
        return {"missions": list(reversed(missions.values())), "warnings": warnings}

    def run(self) -> None:
        if self.handoff_check:
            threading.Thread(target=self.watch_permissions, daemon=True, name="reviews").start()
        while not self.stopped.wait(4):
            try:
                self.refresh()
                self.check_deadlines()
                if self.poll_attention:
                    self.poll_attention()
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                print(
                    "Mission check failed. Will retry without relaunching.",
                    file=sys.stderr,
                    flush=True,
                )

    def watch_permissions(self) -> None:
        while self.handoff_check and not self.stopped.wait(4):
            try:
                self.handoff_check()
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                IndexError,
                sqlite3.Error,
            ):
                print(
                    "Permission check failed. Check review receipts.", file=sys.stderr, flush=True
                )

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=4)

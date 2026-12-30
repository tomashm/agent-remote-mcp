"""Durable launch receipts. Observing a helper never grants terminal control."""

import json
import os
import secrets
import sqlite3
import stat
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from .backend import Agent, Live, timestamp
from .config import private_config
from .decisions import History, database
from .projects import get_project
from .sessions import Sessions
from .signals import decode_session


class Policy(BaseModel, extra="forbid"):
    registration_seconds: int = Field(default=90, ge=30, le=600, strict=True)
    retention_days: int = Field(default=7, ge=1, le=90, strict=True)


def checkout(root: Path, cwd: Path) -> bool:
    """Require both directions of the Git link. Never run project code or expand roots."""
    try:
        if not cwd.is_absolute() or cwd.resolve(strict=True) != cwd:
            return False
        owner = next((p for p in (cwd, *cwd.parents) if p == root or (p / ".git").exists()), None)
        if owner == root:
            return True
        if not owner:
            return False
        link = owner / ".git"
        if not link.is_file() or link.is_symlink() or link.stat().st_size > 4096:
            return False
        prefix, _, target = link.read_text().strip().partition(": ")
        admin = (owner / target).resolve(strict=True)
        if prefix != "gitdir" or admin.parent != root / ".git/worktrees":
            return False
        back = admin / "gitdir"
        common = admin / "commondir"
        if any(
            p.is_symlink() or not p.is_file() or p.stat().st_size > 4096 for p in (back, common)
        ):
            return False
        return (admin / back.read_text().strip()).resolve(strict=True) == link and (
            admin / common.read_text().strip()
        ).resolve(strict=True) == root / ".git"
    except (OSError, ValueError, StopIteration):
        return False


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
            and row["anchor"] == tab.workspace_id
        )
    return row["target"] == tab.target and row["anchor"] == session.title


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


class Missions:
    def __init__(self, backend: Sessions):
        self.backend = backend
        self.policy = private_config("missions", Policy) or Policy()
        self.cmux_events = (private_config("attention", History) or History()).cmux_events
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name="missions")
        self.offsets: dict[int, int] = {}

    def reserve(
        self, project: str, agent: Agent, mission_id: str | None, request_id: str | None
    ) -> tuple[str, str]:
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
        return uid, mission_id or uid

    def spawn(
        self,
        project: str,
        agent: Agent,
        task: str,
        one_shot: bool,
        mission_id: str | None,
        request_id: str | None,
    ) -> dict:
        uid, mission = self.reserve(project, agent, mission_id, request_id)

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
                result = self.backend.spawn(project, agent, task, bind=bind)
        except (ValueError, OSError, TypeError, KeyError, sqlite3.Error) as exc:
            with database() as db:
                db.execute("UPDATE launches SET status='failed' WHERE id=?", (uid,))
            raise ValueError(
                f"Launch could not be confirmed. Check list_missions for {mission}. Do not restart automatically."
            ) from exc
        sid = result.get("id")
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
                    result.pop("_pid", None),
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
            pending = [r for r in rows if r["status"] in ("starting", "registering")]
            live = self.backend.external()[0] if any(r["target"] for r in pending) else {}
            with database() as db:
                cutoff = time.time() - 86400 * self.policy.retention_days
                if rows[0]["created"] < cutoff:
                    for mission in {r["mission"] for r in rows}:
                        if not db.execute(
                            "SELECT 1 FROM launches WHERE mission=? AND created>=?",
                            (mission, cutoff),
                        ).fetchone():
                            db.execute(
                                "DELETE FROM participants WHERE start IN (SELECT id FROM launches WHERE mission=?)",
                                (mission,),
                            )
                            db.execute("DELETE FROM launches WHERE mission=?", (mission,))
                for row in pending:
                    matches = [s for s, root in live.values() if bound(row, s, root)]
                    if row["status"] == "registering" and len(matches) == 1:
                        agent = matches[0]
                        db.execute(
                            """UPDATE launches SET status='confirmed',session=?,pid=?,state=?
                            WHERE id=? AND status='registering'""",
                            (agent.id, agent.pid, agent.state, row["id"]),
                        )
                        db.execute("DELETE FROM followups WHERE id=?", (row["id"],))
                    elif time.time() - row["created"] >= self.policy.registration_seconds:
                        db.execute(
                            """UPDATE launches SET status='failed' WHERE id=? AND status IN ('starting','registering')""",
                            (row["id"],),
                        )
                        db.execute(
                            "UPDATE followups SET status='failed',waiting_for='Registration failed. Check the original terminal before retrying.' WHERE id=?",
                            (row["id"],),
                        )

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
        return {"missions": list(reversed(missions.values())), "warnings": warnings}

    def run(self) -> None:
        while not self.stopped.wait(4):
            try:
                self.refresh()
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                print(
                    "Mission check failed. Will retry without relaunching.",
                    file=sys.stderr,
                    flush=True,
                )

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=4)

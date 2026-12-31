"""Durable decisions shared by a user's local agents and authorized control clients."""

import asyncio
import json
import os
import secrets
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, Field, StrictBool

from .backend import timestamp, validate_prompt
from .config import private_config
from .notifications import Notifications
from .projects import get_project
from .sessions import Sessions

ACK_TIMEOUT = 60

WITH_SOURCE = """SELECT decisions.*,chief_answers.answer AS chief_answer,overridden,prior_receipt
                 FROM decisions LEFT JOIN chief_answers USING(id)"""


class RemoteControl(BaseModel, extra="forbid"):
    url: str = Field(pattern=r"^https://claude\.ai/code/[A-Za-z0-9_-]{8,128}$")
    native_push: StrictBool = False


class History(BaseModel, extra="forbid"):
    codex_decline: StrictBool = False
    codex_handoff_when_locked: StrictBool = False
    cmux_events: StrictBool = True
    remote_control: dict[
        Annotated[str, Field(pattern=r"^claude/[a-f0-9-]{36}$")], RemoteControl
    ] = {}
    retention_days: int = Field(default=7, ge=0, le=365, strict=True)
    include_summary: StrictBool = True


@contextmanager
def database() -> Generator[sqlite3.Connection]:
    path = Path.home() / ".config/agent-remote-mcp/decisions.sqlite3"
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Decision storage must be a private file owned by you (mode 600).")
    finally:
        os.close(fd)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS decisions(
            id TEXT PRIMARY KEY, root TEXT NOT NULL, session TEXT NOT NULL, created REAL NOT NULL,
            request TEXT NOT NULL, token TEXT NOT NULL, notification TEXT NOT NULL,
            answer TEXT, answered REAL, delivered REAL, acknowledged REAL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS chief_answers(
            id TEXT PRIMARY KEY, seq INTEGER UNIQUE NOT NULL, answer TEXT NOT NULL,
            overridden REAL, prior_receipt TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS followups(
            id TEXT PRIMARY KEY, root TEXT NOT NULL, created REAL NOT NULL, session TEXT,
            target TEXT, original TEXT, status TEXT NOT NULL, workspace TEXT, waiting_for TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS attention_alerts(
            root TEXT NOT NULL, item TEXT NOT NULL, sent REAL NOT NULL, PRIMARY KEY(root,item))""")
        db.execute("""CREATE TABLE IF NOT EXISTS last_attention(
            root TEXT NOT NULL, session TEXT NOT NULL, created REAL NOT NULL,
            kind TEXT NOT NULL, summary TEXT, blocked INTEGER DEFAULT 0, PRIMARY KEY(root,session))""")
        db.execute("""CREATE TABLE IF NOT EXISTS events(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, root TEXT NOT NULL, session TEXT NOT NULL,
            created REAL NOT NULL, kind TEXT NOT NULL, summary TEXT, message_id TEXT,
            push_after REAL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS input_waits(
            root TEXT, session TEXT, fingerprint TEXT, since REAL, seen REAL,
            PRIMARY KEY(root,session))""")
        db.execute("""CREATE TABLE IF NOT EXISTS working(
            root TEXT NOT NULL, session TEXT NOT NULL, seen REAL NOT NULL, PRIMARY KEY(root,session))""")
        db.execute("""CREATE TABLE IF NOT EXISTS permissions(
            root TEXT NOT NULL, session TEXT NOT NULL, created REAL NOT NULL,
            action TEXT NOT NULL, closed REAL, alert TEXT DEFAULT 'pending', attempted REAL,
            PRIMARY KEY(root,session))""")
        db.execute("""CREATE TABLE IF NOT EXISTS launches(
            id TEXT PRIMARY KEY, mission TEXT NOT NULL, root TEXT NOT NULL,
            agent TEXT NOT NULL, created REAL NOT NULL, request TEXT, adapter TEXT,
            target TEXT, anchor TEXT, session TEXT, pid INTEGER, status TEXT NOT NULL,
            state TEXT, submitted TEXT DEFAULT 'unconfirmed', UNIQUE(root,request))""")
        db.execute("""CREATE TABLE IF NOT EXISTS participants(
            start TEXT NOT NULL, session TEXT NOT NULL, seen REAL NOT NULL,
            state TEXT NOT NULL, worktree INTEGER, PRIMARY KEY(start,session))""")
        db.execute("""CREATE TABLE IF NOT EXISTS deadlines(
            mission TEXT PRIMARY KEY, due REAL NOT NULL, claimed REAL, attempts TEXT,
            checked REAL, report TEXT, alert TEXT NOT NULL DEFAULT 'pending')""")
        db.execute("""CREATE TABLE IF NOT EXISTS declines(
            id TEXT PRIMARY KEY, created REAL NOT NULL, state TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS handoffs(
            source TEXT NOT NULL, requested REAL NOT NULL, root TEXT NOT NULL,
            target TEXT UNIQUE NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
            PRIMARY KEY(source,requested))""")
        yield db


def describe(row: sqlite3.Row) -> dict[str, Any]:
    failure = None
    if row["acknowledged"] is not None:
        state = "read"
    elif row["answered"] is None:
        state = "open"
    elif time.time() - (row["delivered"] or row["answered"]) >= ACK_TIMEOUT:
        state = "failed"
        failure = "No acknowledgement" if row["delivered"] else "No pickup"
    else:
        state = "delivered" if row["delivered"] else "queued"
    result = {
        "id": row["id"],
        "session_id": row["session"],
        "project": Path(row["root"]).name,
        "created_at": timestamp(row["created"]),
        **json.loads(row["request"]),
        "notification": row["notification"],
        "answer": row["answer"],
        "status": state,
        "failure": failure,
        "answered_at": timestamp(row["answered"]) if row["answered"] else None,
        "delivered_at": timestamp(row["delivered"]) if row["delivered"] else None,
        "read_at": timestamp(row["acknowledged"]) if row["acknowledged"] else None,
    }
    if row["chief_answer"] is not None:
        result["answered_by"] = "chief"
        if row["overridden"] is not None:
            result["answered_by"] = "user" if row["answer"] is not None else None
            result["overridden_at"] = timestamp(row["overridden"])
            result["prior_receipt"] = row["prior_receipt"]
            if row["prior_receipt"] != "queued":
                result["warning"] = (
                    "The requester already received the chief's answer. Check with the agent. "
                    "Changing the inbox cannot undo work or guarantee pickup of a correction."
                )
    return result


class Decisions:
    def __init__(self, backend: Sessions, notifications: Notifications | None):
        from .signals import Feed

        self.backend = backend
        self.feed = Feed(self)
        self.notifications = notifications
        self.wake: threading.Event | None = None
        self.consult: Callable[[str], bool] | None = None
        self.history = private_config("attention", History) or History()

    def record(self, project: str, sid: str, kind: str, text: str) -> None:
        if not self.history.retention_days:
            return
        try:
            root = get_project(self.backend.roots, project)
            with database() as db:
                self.event(db, str(root), sid, kind, text)
        except (OSError, ValueError, sqlite3.Error):
            print("Could not store attention history.", file=sys.stderr)

    def event(
        self,
        db: sqlite3.Connection,
        root: str,
        sid: str,
        kind: str,
        text: str,
        *,
        message_id: str | None = None,
        push: bool = False,
    ) -> int | None:
        """Commit the transition, voice event and any pending push together."""
        now = time.time()
        keep = self.history.retention_days
        summary = " ".join(text.split())[:160] if keep and self.history.include_summary else None
        if keep:
            db.execute(
                """INSERT INTO last_attention(root,session,created,kind,summary)
                   VALUES(?,?,?,?,?) ON CONFLICT(root,session) DO UPDATE SET
                   created=excluded.created,kind=excluded.kind,summary=excluded.summary""",
                (root, sid, now, kind, summary),
            )
        if keep or push:
            event = db.execute(
                """INSERT INTO events(root,session,created,kind,summary,message_id,push_after)
                   VALUES(?,?,?,?,?,?,?)""",
                (root, sid, now, kind, summary, message_id, now if push else None),
            )
            if self.wake:
                self.wake.set()
            return event.lastrowid
        return None

    def message_event(self, project: str, sid: str) -> None:
        """Record activity without copying the instruction or replacing a pending alert."""
        if not self.wake or not self.history.retention_days:
            return
        try:
            root = get_project(self.backend.roots, project)
            with database() as db:
                db.execute(
                    "INSERT INTO events(root,session,created,kind) VALUES(?,?,?,'message')",
                    (str(root), sid, time.time()),
                )
            self.wake.set()
        except (sqlite3.Error, ValueError, OSError):
            print("Could not record message activity.", file=sys.stderr)

    def events(self, after: int | None) -> dict:
        """A missing cursor starts at the current end. Each client keeps its own position."""
        if not self.history.retention_days:
            return {"events": [], "cursor": 0, "disabled": True}
        roots = [str(p) for p in self.backend.roots.values() if p.is_dir() and p.resolve() == p]
        scope = ",".join("?" for _ in roots)
        with database() as db:
            if after is None:
                cursor = db.execute(
                    "SELECT coalesce(max(seq),0) FROM sqlite_sequence WHERE name='events'"
                ).fetchone()[0]
                return {"events": [], "cursor": cursor}
            rows = db.execute(
                f"""SELECT * FROM events WHERE seq>? AND root IN ({scope}) AND created>?
                    ORDER BY seq LIMIT 25""",
                (after, *roots, time.time() - self.history.retention_days * 86400),
            ).fetchall()
        return {
            "cursor": rows[-1]["seq"] if rows else after,
            "events": [
                {
                    "project": Path(row["root"]).name,
                    "session_id": row["session"],
                    "at": timestamp(row["created"]),
                    "kind": row["kind"],
                    "summary": row["summary"] if self.history.include_summary else None,
                    "message_id": row["message_id"],
                }
                for row in rows
            ],
        }

    def recent(self, observed: dict[tuple[str, str], str | None]) -> dict[tuple[str, str], dict]:
        """Timestamp the transition into a blocker, never the poll that re-reads it."""
        now = time.time()
        roots = {
            name: str(p)
            for name, p in self.backend.roots.items()
            if p.is_dir() and p.resolve() == p
        }
        if not roots:
            return {}
        scope = ",".join("?" for _ in roots)
        with database() as db:
            db.execute(
                f"""DELETE FROM events WHERE root IN ({scope}) AND created<=?
                   AND (push_after IS NULL OR created<=?)""",
                (*roots.values(), now - self.history.retention_days * 86400, now - 86400),
            )
            db.execute(
                f"DELETE FROM last_attention WHERE root IN ({scope}) AND created<=?",
                (*roots.values(), now - self.history.retention_days * 86400),
            )
            if not self.history.retention_days:
                return {}
            # Recover alerts for outstanding sends across restarts, even if a notifier
            # ran before the per-session record was saved.
            db.execute(
                f"""INSERT OR IGNORE INTO last_attention(root,session,created,kind,summary)
                    SELECT f.root,f.session,max(a.sent),'delivery',
                           CASE WHEN ? THEN 'Unconfirmed message delivery' END
                    FROM followups f JOIN attention_alerts a ON a.root=f.root AND a.item=f.id
                    WHERE f.root IN ({scope}) AND f.session IS NOT NULL AND a.sent>?
                    GROUP BY f.root,f.session""",
                (
                    self.history.include_summary,
                    *roots.values(),
                    now - self.history.retention_days * 86400,
                ),
            )
            if not self.history.include_summary:
                db.execute(
                    f"UPDATE events SET summary=NULL WHERE root IN ({scope}) AND summary IS NOT NULL",
                    tuple(roots.values()),
                )
                db.execute(
                    f"UPDATE last_attention SET summary=NULL WHERE root IN ({scope})",
                    tuple(roots.values()),
                )
            for (project, sid), reason in observed.items():
                if project not in roots:
                    continue
                key = (roots[project], sid)
                if reason:
                    changed = db.execute(
                        """INSERT INTO last_attention(root,session,created,kind,summary,blocked)
                        VALUES(?,?,?,'input',?,1) ON CONFLICT(root,session) DO UPDATE SET
                        created=excluded.created,kind='input',summary=excluded.summary,blocked=1
                        WHERE blocked=0""",
                        (*key, now, reason[:160] if self.history.include_summary else None),
                    ).rowcount
                    if changed:
                        db.execute(
                            """INSERT INTO events(root,session,created,kind,summary)
                               SELECT root,session,created,kind,summary FROM last_attention
                               WHERE root=? AND session=?""",
                            key,
                        )
                        if self.wake:
                            self.wake.set()
                else:
                    db.execute(
                        "UPDATE last_attention SET blocked=0 WHERE root=? AND session=? AND blocked=1",
                        key,
                    )
            rows = db.execute(
                f"SELECT * FROM last_attention WHERE root IN ({scope}) ORDER BY created DESC",
                tuple(roots.values()),
            )
            return {
                (Path(row["root"]).name, row["session"]): {
                    "at": timestamp(row["created"]),
                    "seconds_ago": max(0, int(now - row["created"])),
                    "kind": row["kind"],
                    "summary": row["summary"],
                }
                for row in rows
            }

    def owner(self, sid: str) -> tuple[str, Path]:
        if self.backend.direct.owns(sid):
            job = self.backend.direct.read(sid, 1, False, None)
            return sid, get_project(self.backend.roots, job["project"])
        # A local CLI can identify its own surface even before it knows the session ID.
        if sid.startswith(("cmux:", "herdr:")):
            adapter, target = sid.split(":", 1)
            live, _ = self.backend.external()
            matches = [
                (s.id, root)
                for s, root in live.values()
                if s.terminal and (s.terminal.adapter, s.terminal.target) == (adapter, target)
            ]
            if len(matches) != 1:
                raise ValueError("Cannot identify a unique live agent for this terminal.")
            return matches[0]
        session, root = self.backend.resolve(sid)
        return session.id, root

    def request(
        self,
        session_id: str,
        question: str,
        options: list[str],
        recommendation: str | None,
        needs_local_presence: bool,
        details: str | None,
    ) -> dict[str, Any]:
        for text in (question, *options, recommendation, details):
            if text is not None:
                validate_prompt(text)
        if len({option.strip() for option in options}) != len(options):
            raise ValueError("Choose distinct options.")
        sid, root = self.owner(session_id)
        request = json.dumps(
            {
                "question": question,
                "options": options,
                "recommendation": recommendation,
                "needs_local_presence": needs_local_presence,
                "details": details,
            }
        )
        uid = secrets.token_hex(12)
        token = secrets.token_urlsafe(32)
        with database() as db:
            db.execute(
                """INSERT INTO decisions(id,root,session,created,request,token,notification)
                   VALUES(?,?,?,?,?,?,'pending')""",
                (uid, str(root), sid, time.time(), request, token),
            )
        # Never hold the write lock while consulting the chief or notifying the user.
        ticket = {"id": uid, "session_id": sid, "token": token}
        if not needs_local_presence and self.consult:
            try:
                if self.consult(uid):
                    return {**ticket, "notification": "answered_by_chief"}
            except (OSError, ValueError, sqlite3.Error):
                print("Chief unavailable. Leaving the decision with the user.", file=sys.stderr)
            if (current := self.status(uid))["answer"] is not None:
                return {**ticket, "notification": current["notification"]}
        self.record(root.name, sid, "decision", question)
        notification = "not_configured"
        if self.notifications and self.notifications.manual:
            title = "Needed at the computer" if needs_local_presence else "Decision needed"
            try:
                self.notifications.notify_user(question, title, project=root.name)
                notification = "command_completed"
            except ValueError:
                notification = "failed"
        with database() as db:
            db.execute("UPDATE decisions SET notification=? WHERE id=?", (notification, uid))
        return {**ticket, "notification": notification}

    def allowed(self, row: sqlite3.Row) -> bool:
        root = Path(row["root"])
        return (
            self.backend.roots.get(root.name) == root and root.is_dir() and root.resolve() == root
        )

    def find(self, db: sqlite3.Connection, uid: str) -> sqlite3.Row:
        row = db.execute(WITH_SOURCE + " WHERE id=?", (uid,)).fetchone()
        if not row or not self.allowed(row):
            raise ValueError("No matching decision in the selected projects.")
        return row

    def listing(self, include_read: bool, offset: int, limit: int) -> dict[str, Any]:
        roots = [str(p) for p in self.backend.roots.values() if p.is_dir() and p.resolve() == p]
        scope = ",".join("?" for _ in roots)
        where = f"root IN ({scope}) AND (? OR acknowledged IS NULL)"
        with database() as db:
            db.execute("BEGIN")
            count = db.execute(
                f"SELECT count(*) FROM decisions WHERE {where}", (*roots, include_read)
            ).fetchone()[0]
            rows = db.execute(
                WITH_SOURCE + f" WHERE {where} ORDER BY created,decisions.rowid LIMIT ? OFFSET ?",
                (*roots, include_read, limit, offset),
            )
            return {"decisions": [describe(row) for row in rows], "count": count}

    def pending(self) -> set[tuple[str, str]]:
        if not self.backend.roots:
            return set()
        pending = set(self.feed.current())
        with database() as db:
            rows = db.execute("SELECT DISTINCT root,session FROM decisions WHERE answer IS NULL")
            return pending | {
                (Path(row["root"]).name, row["session"]) for row in rows if self.allowed(row)
            }

    def answer(self, uid: str, answer: str | None, override_chief: bool = False) -> dict[str, Any]:
        if answer is not None:
            validate_prompt(answer)
        elif not override_chief:
            raise ValueError("Supply the user's answer.")
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.find(db, uid)
            if override_chief:
                if row["chief_answer"] is None or row["overridden"] is not None:
                    raise ValueError("Only a current chief answer can be overridden.")
                receipt = (
                    "read" if row["acknowledged"] else "delivered" if row["delivered"] else "queued"
                )
                now = time.time()
                db.execute(
                    "UPDATE chief_answers SET overridden=?,prior_receipt=? WHERE id=?",
                    (now, receipt, uid),
                )
                db.execute(
                    """UPDATE decisions SET answer=?,answered=?,delivered=NULL,acknowledged=NULL,
                       notification='overridden' WHERE id=?""",
                    (answer, now if answer else None, uid),
                )
                self.event(
                    db,
                    row["root"],
                    row["session"],
                    "overridden",
                    "Chief answer withdrawn" if answer is None else "Chief answer replaced",
                )
                row = self.find(db, uid)
            elif row["answer"] is None:
                db.execute(
                    """UPDATE decisions SET answer=?, answered=?,
                       notification=CASE WHEN notification='pending' THEN 'answered_by_user'
                                         ELSE notification END WHERE id=?""",
                    (answer, time.time(), uid),
                )
                row = self.find(db, uid)
            elif row["answer"] != answer:
                raise ValueError("A different answer is already recorded.")
            return describe(row)

    def status(self, uid: str) -> dict[str, Any]:
        with database() as db:
            return describe(self.find(db, uid))

    def pickup(self, uid: str, token: str, acknowledge: bool) -> dict[str, Any]:
        with database() as db:
            # An override must not inherit the previous answer's delivery or acknowledgement.
            db.execute("BEGIN IMMEDIATE")
            row = self.find(db, uid)
            if not secrets.compare_digest(row["token"].encode(), token.encode()):
                raise ValueError("Invalid decision pickup token.")
            if acknowledge and row["delivered"] is None:
                raise ValueError("Retrieve the answer before acknowledging it.")
            if row["answer"] is not None:
                if acknowledge:
                    db.execute(
                        "UPDATE decisions SET acknowledged=? WHERE id=? AND acknowledged IS NULL",
                        (time.time(), uid),
                    )
                elif row["delivered"] is None:
                    db.execute(
                        "UPDATE decisions SET delivered=? WHERE id=? AND delivered IS NULL",
                        (time.time(), uid),
                    )
                row = self.find(db, uid)
            return describe(row)

    async def wait(self, uid: str, token: str, timeout: int, acknowledge: bool) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            result = await asyncio.to_thread(self.pickup, uid, token, acknowledge)
            remaining = deadline - time.monotonic()
            if result["answer"] is not None or remaining <= 0:
                return result
            await asyncio.sleep(min(remaining, 0.5))

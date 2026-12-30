"""Verify and decline one live Codex permission prompt at a time."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from . import cmux, handoff, herdr, transcripts
from .attention import Attention
from .backend import DeliveryUnconfirmed, Live, NotIdle, same_uuid, timestamp, uuid
from .decisions import database
from .notifications import Notifications

FOLLOW_UP = (
    "The user declined the preceding permission request. Do not retry it or bypass the "
    "restriction. Continue by a permitted alternative, or wait for the user."
)
WAIT = (
    "The locked-screen policy declined the preceding request. Wait for the user. "
    "A separate Claude review may be pending. Do not retry or delegate this command."
)
STALE = "Cannot verify the same pending Codex permission. No key sent. Refresh what_needs_me."
INVALID = "Confirmation unavailable, expired or incorrect. No key sent."
TTL = 120
ERRORS = (ValueError, OSError, TypeError, KeyError, IndexError, AttributeError, sqlite3.Error)


def records(session: Live) -> tuple[Path, list[dict]]:
    base = transcripts.base_path("codex").resolve(strict=True)
    path = session.transcript
    if path is None:
        # Herdr can identify a conversation without exposing its transcript path.
        candidates = list(base.glob(f"*/*/*/rollout-*-{session.uid}.jsonl"))
        if len(candidates) != 1:
            raise ValueError(STALE)
        path = candidates[0]
    if (
        not path.is_absolute()
        or path.resolve(strict=True) != path
        or not path.is_relative_to(base)
        or not path.name.endswith(f"-{session.uid}.jsonl")
    ):
        raise ValueError(STALE)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            raise ValueError(STALE)
        first = json.loads(f.readline(262144))
        if first["type"] != "session_meta" or first["payload"]["id"] != session.uid:
            raise ValueError(STALE)
        offset = max(0, info.st_size - 524288)
        f.seek(offset)
        if offset:
            f.readline(524288)
        data = f.read(524288)
    if not data.endswith(b"\n"):
        raise ValueError(STALE)
    return path, [json.loads(line) for line in data.splitlines()]


def panel(screen: str, call: dict, cwd: Path) -> str:
    """Require a complete Codex dialog with an explicit Esc refusal."""
    lines = [line.strip() for line in cmux.codex_view(screen).splitlines() if line.strip()]
    edit = "Would you like to make the following edits?"
    command_heading = "Would you like to run the following command?"
    heading = edit if edit in lines else command_heading
    if (
        lines.count(edit) + lines.count(command_heading) != 1
        or lines[-1].casefold() != "press enter to confirm or esc to cancel"
    ):
        raise ValueError(STALE)
    lines = lines[lines.index(heading) :]
    if (
        not re.fullmatch(
            r"(?:› )?[2-9]\. No, and tell Codex what to do differently \(esc\)", lines[-2]
        )
        or sum("(esc)" in line.casefold() for line in lines) != 1
        or any("…" in line or not line.isprintable() for line in lines)
        or sum(line.startswith("› ") for line in lines) != 1
    ):
        raise ValueError(STALE)
    options = [
        i for i, line in enumerate(lines) if re.fullmatch(r"(?:› )?1\. Yes, proceed \(y\)", line)
    ]
    start = next((i for i, line in enumerate(lines) if line.startswith("$ ")), 0)
    if len(options) != 1:
        raise ValueError(STALE)
    if heading == edit:
        if not lines[1].startswith("Description: Apply proposed file edits"):
            raise ValueError(STALE)
        start = next((i for i, line in enumerate(lines) if line.startswith("Destination:")), 0)
    if not 0 < start < options[0]:
        raise ValueError(STALE)
    if call["name"] in ("exec_command", "shell_command") and call["type"] == "function_call":
        args = json.loads(call["arguments"])
        command = args["cmd" if call["name"] == "exec_command" else "command"]
        if not isinstance(command, str) or not command.strip():
            raise ValueError(STALE)
        visible = lines[start : options[0]]
        if heading == edit:
            target = "".join(visible).removeprefix("Destination:").strip()
            files = re.findall(r"(?m)^\*\*\* (?:Add|Update|Delete) File: (.+)$", command)
            if (
                not command.startswith("apply_patch ")
                or len(files) != 1
                or os.path.normpath(cwd / files[0]) != target
            ):
                raise ValueError(STALE)
            return "\n".join(lines)
        visible[0] = visible[0][2:]
        for part in visible:
            command = command.lstrip()
            if not command.startswith(part):
                raise ValueError(STALE)
            command = command[len(part) :]
        if command.strip():
            raise ValueError(STALE)
    elif call["type"] != "custom_tool_call" or call["name"] != "exec":
        raise ValueError(STALE)
    return "\n".join(lines)


@dataclass(frozen=True)
class Prompt:
    id: str
    session: Live
    root: Path
    path: Path
    call_id: str
    event_time: float | None
    command: str | None = field(default=None, repr=False)


def same_session(a: Live, b: Live) -> bool:
    x, y = a.terminal, b.terminal
    return bool(
        x
        and y
        and a.id == b.id
        and a.cwd == b.cwd
        and a.pid == b.pid
        and x.adapter == y.adapter
        and x.target == y.target
        and x.workspace_id == y.workspace_id
        and not y.own
        and not y.recovered
    )


def inspect_prompt(session: Live, root: Path, event_time: float | None) -> Prompt:
    tab = session.terminal
    if (
        session.agent != "codex"
        or uuid(session.uid) != session.uid
        or not tab
        or tab.own
        or tab.recovered
        or session.loaded
    ):
        raise ValueError(STALE)
    path, rows = records(session)
    calls = {}
    for row in rows:
        p = row["payload"]
        if row["type"] == "event_msg" and p.get("type") in (
            "task_started",
            "turn_aborted",
            "task_complete",
        ):
            calls.clear()
        elif row["type"] == "response_item":
            if p.get("type") in ("function_call", "custom_tool_call"):
                calls[p["call_id"]] = row
            elif p.get("type") in ("function_call_output", "custom_tool_call_output"):
                calls.pop(p["call_id"], None)
    if len(calls) != 1:
        raise ValueError(STALE)
    call_id, item = next(iter(calls.items()))
    if not isinstance(call_id, str) or not call_id:
        raise ValueError(STALE)
    # A code-mode call can contain multiple commands. Bind the nested permission
    # event and the entire visible dialog as well as the enclosing call.
    if item["payload"]["type"] == "custom_tool_call" and event_time is None:
        raise ValueError(STALE)
    if tab.adapter == "cmux":
        info = cmux.input_state(session)
        if (
            not info.get("agent")
            or not session.pid
            or not cmux.foreground(session)
            or not same_uuid(tab.workspace_id, info.get("workspace_id"))
            or (not cmux.dialog(info) and event_time is None)
            or info.get("state") == "draft"
            or same_uuid(tab.target, os.environ.get("CMUX_SURFACE_ID"))
        ):
            raise ValueError(STALE)
        anchor = tab.workspace_id
        screen = cmux.run("cmux", "read-screen", "--surface", tab.target)
    else:
        current = herdr.command("agent", "get", tab.target)["agent"]
        if (
            current["pane_id"] != tab.target
            or current["agent_status"] != "blocked"
            or herdr.conversation_id(current) != session.uid
            or current["agent"].lower() != "codex"
            or tab.target == os.environ.get("HERDR_PANE_ID")
        ):
            raise ValueError(STALE)
        anchor = current["terminal_id"]
        if not anchor:
            raise ValueError(STALE)
        screen = herdr.screen(session, lines=100)
    body = panel(screen, item["payload"], session.cwd)
    binding = [
        session.id,
        str(root),
        str(session.cwd),
        str(path),
        tab.adapter,
        tab.target,
        anchor,
        session.pid,
        event_time,
        item,
        body,
    ]
    uid = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()[:24]
    command = handoff.exact_command(item["payload"], body, session.cwd)
    return Prompt(uid, session, root, path, call_id, event_time, command)


def cancelled(prompt: Prompt, current: Live) -> bool:
    if not same_session(prompt.session, current):
        return False
    path, rows = records(current)
    if path != prompt.path:
        return False
    aborted = False
    for row in reversed(rows):
        p = row["payload"]
        if row["type"] == "event_msg":
            if p.get("type") in ("task_started", "task_complete"):
                return False
            if p.get("type") == "turn_aborted":
                aborted = p.get("reason") == "interrupted"
        if row["type"] == "response_item" and p.get("call_id") == prompt.call_id:
            return bool(
                aborted
                and p.get("type") in ("function_call_output", "custom_tool_call_output")
                and re.fullmatch(
                    r"(?:Wall time: [\d.]+ seconds\n)?aborted by user(?: after [\d.]+s)?",
                    p["output"].strip(),
                )
            )
    return False


class Declines:
    def __init__(self, attention: Attention, notifications: Notifications):
        self.attention = attention
        self.inbox = attention.inbox
        self.backend = self.inbox.backend
        self.notifications = notifications
        self.lock = threading.Lock()
        self.challenges: dict[str, tuple[str, str, float]] = {}

    def snapshot(self, sid: str) -> Prompt:
        live, _ = self.backend.external()
        session, root = live[sid]
        tab = session.terminal
        if not tab or any(
            other.id != sid and other.terminal and other.terminal.target == tab.target
            for other, _ in live.values()
        ):
            raise ValueError(STALE)
        event = self.inbox.feed.current().get((root.name, sid))
        when = datetime.fromisoformat(event["created_at"]).timestamp() if event else None
        return inspect_prompt(session, root, when)

    def annotate(self, items: list[dict]) -> None:
        for item in items:
            if item["kind"] not in ("permission", "input") or not item["session_id"].startswith(
                "codex/"
            ):
                continue
            try:
                prompt = self.snapshot(item["session_id"])
                if prompt.root.name != item["project"] or (
                    item["kind"] == "permission"
                    and (
                        not prompt.event_time or timestamp(prompt.event_time) != item["created_at"]
                    )
                ):
                    continue
            except ERRORS:
                continue
            item.update(
                permission_id=prompt.id,
                next="Only on the user's explicit request, use decline_permission. Approval stays local.",
            )

    def begin(self, uid: str, actor: str, sid: str) -> dict:
        manual = self.notifications.manual
        if (
            not manual
            or manual.stdin != "{message}"
            or any("message" in arg for arg in manual.argv)
        ):
            raise ValueError("A private stdin notification command is required.")
        now = time.time()
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM declines WHERE created<?", (now - 86400,))
            if db.execute(
                """SELECT 1 FROM declines WHERE (created>? AND state!='declined')
                   OR (id=? AND state NOT IN ('pending','invalid','failed'))""",
                (now - TTL, uid),
            ).fetchone():
                raise ValueError(
                    "Confirmation pending, rate limited or already handled. Check the original receipt."
                )
            db.execute("INSERT OR REPLACE INTO declines VALUES(?,?,'pending')", (uid, now))
        code = f"{secrets.randbelow(100_000_000):08}"
        try:
            self.notifications.notify_user(
                f"Decline Codex request {uid[:6]} in session {sid[6:14]}? Only if you requested this, give your control client {code} within two minutes. Otherwise ignore.",
                "Confirm Codex refusal",
            )
        except ValueError:
            self.finish(uid, "failed")
            raise
        self.challenges = {uid: (actor, code, time.monotonic() + TTL)}
        return {
            "status": "confirmation_required",
            "permission_id": uid,
            "expires_in": TTL,
            "next": f"Check the refusal reference {uid[:6]} with the user, then ask for the eight digits sent privately. Never guess or obtain them from any tool.",
        }

    def finish(self, uid: str, state: str) -> None:
        with database() as db:
            db.execute("UPDATE declines SET state=? WHERE id=?", (state, uid))
        print(f"{timestamp()} Codex refusal {uid} {state}", file=sys.stderr, flush=True)

    def handle(self, actor: str, sid: str, uid: str, code: str | None) -> dict:
        if not actor or not sid.startswith("codex/") or not uuid(sid[6:]):
            raise ValueError(INVALID)
        with self.lock:
            if code is not None:
                challenge = self.challenges.get(uid)
                if not challenge or actor != challenge[0]:
                    raise ValueError(INVALID)
                del self.challenges[uid]
                if (
                    time.monotonic() >= challenge[2]
                    or not code.isascii()
                    or not secrets.compare_digest(code, challenge[1])
                ):
                    self.finish(uid, "invalid")
                    raise ValueError(INVALID)
            with self.backend._command_lock:
                try:
                    prompt = self.snapshot(sid)
                except ERRORS:
                    raise ValueError(STALE) from None
                if prompt.id != uid:
                    raise ValueError(STALE)
                if code is None:
                    return self.begin(uid, actor, sid)
                with database() as db:
                    if not db.execute(
                        "UPDATE declines SET state='claimed' WHERE id=? AND state='pending' AND created>?",
                        (uid, time.time() - TTL),
                    ).rowcount:
                        raise ValueError(INVALID)
                if not self.escape(prompt):
                    return unconfirmed()
            return self.follow_up(prompt)

    def escape(self, prompt: Prompt, locked: int | None = None) -> bool:
        """Recheck the claimed prompt under the command lock. Send at most one key."""
        try:
            if self.snapshot(prompt.session.id).id != prompt.id or (
                locked is not None and handoff.locked_since() != locked
            ):
                raise ValueError(STALE)
        except ERRORS:
            self.finish(prompt.id, "changed")
            raise ValueError(STALE) from None
        tab = prompt.session.terminal
        assert tab
        try:
            if tab.adapter == "cmux":
                cmux.run("cmux", "send-key", "--surface", tab.target, "escape")
            else:
                herdr.command("agent", "send-keys", tab.target, "esc")
        except ERRORS:
            self.finish(prompt.id, "unconfirmed")
            return False
        return True

    def check_locked(self) -> None:
        """Only the local control server's timer can initiate a handoff."""
        if not self.inbox.history.codex_handoff_when_locked:
            return
        for (project, sid), item in self.inbox.feed.current().items():
            if not sid.startswith("codex/") or not handoff.GRACE <= item["age_seconds"] < 86400:
                continue
            locked = handoff.locked_since()
            if locked is None:
                return
            requested = datetime.fromisoformat(item["created_at"]).timestamp()
            with database() as db:
                if db.execute(
                    "SELECT 1 FROM handoffs WHERE source=? AND requested=?", (sid, requested)
                ).fetchone():
                    continue
            with self.lock, self.backend._command_lock:
                try:
                    prompt = self.snapshot(sid)
                except ERRORS:
                    continue
                if prompt.root.name != project or prompt.event_time != requested:
                    continue
                target = "claude/" + str(uuid4())
                now = time.time()
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("DELETE FROM handoffs WHERE created<?", (now - 86400,))
                    db.execute("DELETE FROM declines WHERE created<?", (now - 86400,))
                    if db.execute("SELECT 1 FROM declines WHERE id=?", (prompt.id,)).fetchone():
                        continue
                    if not db.execute(
                        "INSERT OR IGNORE INTO handoffs VALUES(?,?,?,?,'unconfirmed',?)",
                        (sid, requested, str(prompt.root), target, now),
                    ).rowcount:
                        continue
                    db.execute("INSERT INTO declines VALUES(?,?,'claimed')", (prompt.id, now))
                try:
                    sent = self.escape(prompt, locked)
                except ERRORS:
                    sent = False
            if sent and self.follow_up(prompt, WAIT)["status"] == "declined":
                self.transfer(prompt, target)
            else:
                self.notifications.notify_user(
                    "Check the Codex terminal. No handoff attempted.", "Refusal unconfirmed"
                )

    def transfer(self, prompt: Prompt, target: str) -> None:
        state = "not_forwarded"
        if prompt.command:
            with database() as db:
                db.execute("UPDATE handoffs SET state='starting' WHERE target=?", (target,))
            try:
                handoff.launch(
                    prompt.session, prompt.root, self.backend.roots, target, prompt.command
                )
            except ERRORS:
                pass  # Only the new session's hook can confirm receipt.
            state = "launch_unconfirmed"
        with database() as db:
            db.execute(
                "UPDATE handoffs SET state=? WHERE target=? AND state IN ('starting','unconfirmed')",
                (state, target),
            )
            state = db.execute("SELECT state FROM handoffs WHERE target=?", (target,)).fetchone()[0]
            self.inbox.event(
                db, str(prompt.root), prompt.session.id, "handoff", "Claude review: " + state
            )
        if state in ("received", "submitted", "review_requested"):
            message = "Check the new command review in Claude. Verify the exact command there. If missing, check the computer."
        else:
            message = "Codex declined. Claude review unavailable or unconfirmed. Check locally before retrying."
        self.notifications.notify_user(message, "Codex command review")

    def recent(self) -> list[dict]:
        with database() as db:
            return [
                {
                    "session_id": r["source"],
                    "project": Path(r["root"]).name,
                    "review_session_id": r["target"]
                    if r["state"] not in ("not_forwarded", "unconfirmed")
                    else None,
                    "state": r["state"],
                    "created_at": timestamp(r["created"]),
                }
                for r in db.execute(
                    "SELECT * FROM handoffs WHERE created>? ORDER BY created DESC",
                    (time.time() - 86400,),
                )
                if self.inbox.allowed(r)
            ][:10]

    def deliver(self, prompt: Prompt, message: str) -> dict:
        sid = prompt.session.id
        try:
            return self.attention.send(sid, message, idle_in=prompt.root)
        except NotIdle:
            # A local draft can block submission. Queue in the original inbox only.
            tab = prompt.session.terminal
            if not tab or tab.adapter != "cmux" or any(s == sid for _, s in self.inbox.pending()):
                raise
        with self.backend._command_lock:
            current, root = self.backend.resolve(sid)
            if (
                root != prompt.root
                or not cancelled(prompt, current)
                or (root.name, sid) in self.inbox.feed.current()
            ):
                raise ValueError(STALE)
            receipt = cmux.message(current, message)
        return self.attention.track({**receipt, "_root": root, "_target": tab.target})

    def follow_up(self, prompt: Prompt, message: str = FOLLOW_UP) -> dict:
        sid = prompt.session.id
        for _ in range(12):
            time.sleep(0.25)
            try:
                current, root = self.backend.resolve(sid)
                if root != prompt.root or not same_session(prompt.session, current):
                    break
                if not cancelled(prompt, current):
                    continue
                if current.state == "needs_input":
                    continue
            except ERRORS:
                break
            with database() as db:
                db.execute(
                    "UPDATE permissions SET closed=? WHERE root=? AND session=? AND created=? AND closed IS NULL",
                    (time.time(), str(root), sid, prompt.event_time),
                )
                self.inbox.event(
                    db, str(root), sid, "declined", "Codex permission request declined."
                )
            self.finish(prompt.id, "declined")
            result = {
                "status": "declined",
                "delivery": "not_sent",
                "next": "Check the session before sending anything else.",
            }
            try:
                receipt = self.deliver(prompt, message)
                result["delivery"] = receipt["delivery"]
                if receipt.get("message_id"):
                    result["message_id"] = receipt["message_id"]
                if receipt.get("follow_up_id"):
                    result["follow_up_id"] = receipt["follow_up_id"]
            except DeliveryUnconfirmed:
                result["delivery"] = "unknown"
            except ERRORS:
                pass
            print(
                f"{timestamp()} Codex refusal {prompt.id} follow-up {result['delivery']}",
                file=sys.stderr,
                flush=True,
            )
            return result
        self.finish(prompt.id, "unconfirmed")
        return unconfirmed()


def unconfirmed() -> dict:
    return {
        "status": "unconfirmed",
        "delivery": "not_sent",
        "next": "Check locally. Never retry automatically.",
    }

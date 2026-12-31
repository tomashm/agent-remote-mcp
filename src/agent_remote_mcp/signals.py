"""Passive permission signals. Never persist a command, prompt body or tool arguments."""

import base64
import json
import os
import stat
import sys
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from . import hooks, transcripts, waiting
from .backend import AGENTS, Live, project_root, timestamp, uuid
from .decisions import Decisions, database

CLOSE = {"PostToolUse", "PostToolUseFailure", "Stop", "UserPromptSubmit", "SessionEnd", "Interrupt"}
ACTIONS = {
    "Bash": "run a shell command",
    "Shell": "run a shell command",
    "Edit": "edit a file",
    "Write": "write a file",
    "Read": "read a file",
    "WebFetch": "fetch a web page",
}
LOCAL = "Review the permission request on the computer. Never approve it remotely."


def action(tool: object) -> str:
    return ACTIONS.get(str(tool), "use a tool")


def decode_session(value: str) -> str:
    prefix, agent, uid = value.split(":")
    if prefix != "cmux-feed-v1":
        raise ValueError
    provider = AGENTS[base64.b64decode(agent, validate=True).decode().lower()]
    identity = uuid(base64.b64decode(uid, validate=True).decode())
    if not identity:
        raise ValueError
    return f"{provider}/{identity}"


def resolved_at(
    uid: str, created: float, what: str, root: Path, roots: dict[str, Path]
) -> float | None:
    """Claude permission hooks omit the call ID. Match a unique nearby call and its result."""
    calls = set()
    results = {}
    for row in transcripts.claude_events(uid):
        try:
            when = datetime.fromisoformat(row["timestamp"]).timestamp()
            if when < created - 5:
                break
            if project_root(roots, Path(row["cwd"]).resolve()) != root:
                continue
            message = row["message"]
            if (
                when > created
                and row["type"] == "assistant"
                and message.get("stop_reason") == "end_turn"
            ):
                return when
            for block in message["content"]:
                if not isinstance(block, dict):
                    continue
                if (
                    row["type"] == "user"
                    and block.get("type") == "tool_result"
                    and when > created
                    and block.get("tool_use_id")
                ):
                    results[block["tool_use_id"]] = when
                if (
                    row["type"] == "assistant"
                    and block.get("type") == "tool_use"
                    and block.get("id")
                    and when <= created
                    and action(block["name"]) == what
                ):
                    calls.add(block["id"])
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
    if len(calls) == 1:
        return results.get(calls.pop())
    return None


class Feed:
    def __init__(self, inbox: Decisions):
        self.inbox = inbox
        self.offsets: dict[int, int] = {}
        self.lock = threading.Lock()

    def journal(self, path: Path) -> Iterator[tuple[str, Path, float, str, str]]:
        if not path.is_file() or path.is_symlink():
            return
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
                return
            start = self.offsets.get(info.st_ino, 0)
            stream.seek(start if start <= info.st_size else 0)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    break
                if b'"agent.hook.' in line:
                    try:
                        data = json.loads(line)
                        payload = data["payload"]
                        event = payload["hook_event_name"]
                        if payload.get("phase") == "received" and (
                            event == "PermissionRequest" or event in CLOSE
                        ):
                            yield (
                                decode_session(payload["session_id"]),
                                Path(payload["cwd"]),
                                datetime.fromisoformat(data["occurred_at"]).timestamp(),
                                event,
                                action(payload.get("tool_name")),
                            )
                    except (
                        ValueError,
                        KeyError,
                        TypeError,
                        AttributeError,
                        OSError,
                        OverflowError,
                    ):
                        pass
                self.offsets[info.st_ino] = stream.tell()

    def updates(self) -> Iterator[tuple[str, Path, float, str, str]]:
        if self.inbox.backend.adapter == "cmux" and self.inbox.history.cmux_events:
            for name in ("events.jsonl.1", "events.jsonl"):
                try:
                    yield from self.journal(Path.home() / ".cmuxterm" / name)
                except OSError:
                    print("Permission journal unavailable.", file=sys.stderr)
        for file in hooks.directory().glob("*.permission"):
            agent, _, token = file.stem.partition("-")
            identity = uuid(token)
            if not identity or agent not in AGENTS or file.is_symlink():
                continue
            try:
                info = file.stat()
                if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 8192:
                    continue
                data = json.loads(file.read_bytes())
                what = data.get("tool")
                yield (
                    f"{agent}/{identity}",
                    Path(data["cwd"]),
                    info.st_mtime,
                    data["event"],
                    what if what in ACTIONS.values() else "use a tool",
                )
            except (ValueError, TypeError, AttributeError, OSError, KeyError):
                continue

    def current(self) -> dict[tuple[str, str], dict]:
        with self.lock:
            # Commit the cursor only after a successful transaction. Replay is idempotent.
            before = self.offsets.copy()
            try:
                return self.sync()
            except Exception:
                self.offsets = before
                raise

    def sync(self) -> dict[tuple[str, str], dict]:
        now = time.time()
        roots = self.inbox.backend.roots
        # Read files before acquiring the SQLite write lock.
        changes = {}
        for sid, cwd, when, event, what in self.updates():
            when = round(when, 3)
            if not cwd.is_absolute() or not now - 86400 <= when <= now + 5:
                continue
            root = project_root(roots, cwd.resolve())
            if not root:
                continue
            key = (str(root), sid)
            if key not in changes or when > changes[key][0]:
                changes[key] = (when, event, what)
        result = {}
        with database() as db:
            # A terminal may omit PostToolUse. Reconcile before alerting, including
            # requests persisted by an earlier server process.
            candidates = {
                (row["root"], row["session"]): (row["created"], "PermissionRequest", row["action"])
                for row in db.execute("SELECT * FROM permissions WHERE closed IS NULL")
                if self.inbox.allowed(row)
            }
            matched = {}
            for (path, sid), (when, event, what) in (candidates | changes).items():
                if event != "PermissionRequest":
                    continue
                agent, _, uid = sid.partition("/")
                resolved = None
                if agent == "claude":
                    resolved = resolved_at(uid, when, what, Path(path), roots)
                elif agent == "codex":
                    session = Live("codex", uid, Path(path), "", "unknown", timestamp(when))
                    log = waiting.evidence(session, Path(path), roots)
                    if log.state in ("idle", "interrupted") and log.at > when:
                        resolved = log.at
                if resolved:
                    matched[path, sid] = when
                    changes[path, sid] = (resolved, "PostToolUse", what)
            if changes:
                db.execute("BEGIN IMMEDIATE")
            for (path, sid), (when, event, what) in changes.items():
                if event != "PermissionRequest":
                    if db.execute(
                        """UPDATE permissions SET closed=?,alert=CASE WHEN alert='pending' THEN 'resolved_before_send' ELSE alert END
                        WHERE root=? AND session=? AND created<=? AND closed IS NULL RETURNING alert""",
                        (when, path, sid, matched.get((path, sid), when)),
                    ).fetchone():
                        print(
                            f"{timestamp()} permission resolved, no further alerts",
                            file=sys.stderr,
                            flush=True,
                        )
                    continue
                if db.execute(
                    """INSERT INTO permissions(root,session,created,action) VALUES(?,?,?,?)
                    ON CONFLICT(root,session) DO UPDATE SET created=excluded.created,action=excluded.action,
                    closed=NULL,alert='pending',attempted=NULL WHERE created<excluded.created
                    AND (closed IS NULL OR closed<excluded.created)""",
                    (path, sid, when, what),
                ).rowcount:
                    self.inbox.event(db, path, sid, "input", "Permission required to " + what)
            for row in db.execute(
                "SELECT * FROM permissions WHERE closed IS NULL ORDER BY created"
            ):
                if self.inbox.allowed(row):
                    project = Path(row["root"]).name
                    result[project, row["session"]] = {
                        "kind": "permission",
                        "project": project,
                        "session_id": row["session"],
                        "question": f"Allow the agent to {row['action']}?",
                        "wording": "safe summary",
                        "action": row["action"],
                        "created_at": timestamp(row["created"]),
                        "age_seconds": max(0, int(now - row["created"])),
                        "needs_local_presence": True,
                        "notification": row["alert"]
                        if self.inbox.notifications
                        else "not_configured",
                        "next": LOCAL,
                    }
                    route = self.inbox.history.remote_control.get(row["session"])
                    if route:
                        result[project, row["session"]].update(
                            remote_control_url=route.url,
                            needs_local_presence=False,
                            next="Open this exact session in Claude Remote Control yourself or review on the computer. Never relay approval.",
                        )
                    elif (
                        self.inbox.history.codex_handoff_when_locked
                        and db.execute(
                            "SELECT 1 FROM handoffs WHERE target=? AND root=? AND state='review_requested'",
                            (row["session"], row["root"]),
                        ).fetchone()
                    ):
                        result[project, row["session"]].update(
                            command_review=True,
                            next="Check this review yourself in Claude Remote Control. If unavailable, check the computer. Never relay approval.",
                        )
        return result

    def check(self) -> set[str]:
        alerts = self.inbox.notifications
        if not alerts:
            return set()
        items = self.current()
        for (project, sid), item in items.items():
            with alerts.lock:
                requested = any(k[0] == sid for k in alerts.watches)
            enabled = (
                alerts.config.notify_on_attention or alerts.config.notify_on_input or requested
            )
            route = self.inbox.history.remote_control.get(sid)
            delegated = route and route.native_push
            status = "native_push" if delegated else "sending" if enabled else "disabled"
            now = time.time()
            key = (
                str(self.inbox.backend.roots[project]),
                sid,
                datetime.fromisoformat(item["created_at"]).timestamp(),
            )
            with database() as db:
                claimed = db.execute(
                    """UPDATE permissions SET alert=?,attempted=? WHERE root=? AND session=?
                    AND created=? AND closed IS NULL AND (alert='pending' OR (alert='failed' AND attempted<?)
                    OR (alert='disabled' AND ?))""",
                    (status, now, *key, now - 60, enabled),
                ).rowcount
            if not claimed:
                continue
            if enabled and not delegated:
                title = project[:48] + " · Permission needed"
                text = item["question"] + (
                    " Review it in Claude Remote Control."
                    if route or item.get("command_review")
                    else " Review it on the computer."
                )
                if (
                    alerts.config.notify_on_attention
                    and not alerts.config.notify_on_input
                    and not requested
                ):
                    try:
                        alerts.notify_user(text, title)
                        ok = True
                    except ValueError:
                        ok = False
                else:
                    ok = alerts.broadcast(title, text)
                status = "command_completed" if ok else "failed"
                with database() as db:
                    db.execute(
                        "UPDATE permissions SET alert=? WHERE root=? AND session=? AND created=?",
                        (status, *key),
                    )
                if ok and requested:
                    with alerts.lock:
                        for k in list(alerts.watches):
                            if k[0] == sid:
                                alerts.watches.pop(k)
            reason = "requested" if requested else "permission event" if enabled else "policy off"
            if delegated:
                reason = "native notification selected, local push skipped"
            print(
                f"{timestamp()} permission alert {status} ({reason})", file=sys.stderr, flush=True
            )
        return {sid for _, sid in items}

"""Read-only session observations. No process arguments, drafts or raw output leave a probe."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import cmux, composer, herdr, transcripts
from .backend import Live, choice_visible, project_root, timestamp, uuid, visible_prompt
from .decisions import Decisions, database
from .local import run
from .projects import checkout

ACTIVITY_WINDOW = 120


def seconds(value: object) -> float:
    try:
        if isinstance(value, str):
            return datetime.fromisoformat(value).timestamp()
    except (OSError, ValueError, OverflowError):
        pass
    return 0


def local_prompt(text: str) -> str | None:
    """Accept a current prompt line, never a mention of authentication in scrollback."""
    if not text.strip():
        return None
    line = text.rstrip().splitlines()[-1].strip()
    if re.fullmatch(
        r"(?i)(?:please )?(?:(?:use|confirm with|authenticate (?:using|with)|waiting for|touch) )?"
        r"touch id(?: (?:to|for) [^\n]{1,100})?[.…:! ]*",
        line,
    ):
        return "Touch ID"
    if re.fullmatch(
        r"(?i)(?:confirm user presence for key .*|(?:please )?touch (?:your |the )?security key[.…:! ]*)",
        line,
    ):
        return "security key"
    if re.fullmatch(
        r"(?i)(?:\[sudo\] )?(?:password(?: for [^:]+)?|enter passphrase for key [^:]+):", line
    ):
        return "local authentication"
    return None


@dataclass(frozen=True)
class Evidence:
    state: str = ""
    at: float = 0
    prompt: str | None = None


def events(session: Live, root: Path, roots: dict[str, Path]) -> Iterator[dict]:
    """Read a bounded tail of an exact provider log, most recent event first."""
    if not uuid(session.uid):
        return
    if session.agent == "claude":
        for row in transcripts.claude_events(session.uid):
            cwd = row.get("cwd")
            if isinstance(cwd, str) and project_root(roots, Path(cwd).resolve()) == root:
                yield row
        return
    path = session.transcript
    if not path and session.agent == "codex":
        path = codex_path(session.uid, seconds(session.updated) or time.time())
    base = transcripts.base_path(session.agent).resolve()
    if (
        not path
        or path.suffix != ".jsonl"
        or not path.is_relative_to(base)
        or path.resolve() != path
    ):
        return
    if session.uid not in str(path.relative_to(base)):
        return
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return
        if session.agent == "codex":
            header = json.loads(file.readline(256 * 1024))
            meta = header["payload"]
            if header["type"] != "session_meta" or meta["id"] != session.uid:
                return
            cwd = Path(meta["cwd"])
            owner = project_root(roots, cwd)
            if cwd.resolve() != cwd or not (
                owner == root or (owner is None and checkout(root, cwd))
            ):
                return
        file.seek(max(0, info.st_size - 256 * 1024))
        if file.tell():
            file.readline(256 * 1024)
        lines = file.read(256 * 1024).splitlines()
    for line in reversed(lines):
        try:
            entry = json.loads(line)
            if isinstance(entry, dict):
                yield entry
        except ValueError:
            continue


def evidence(session: Live, root: Path, roots: dict[str, Path]) -> Evidence:
    try:
        for row in events(session, root, roots):
            at = seconds(row.get("timestamp") or row.get("created_at"))
            if not at or at > time.time() + 5:
                continue
            kind = row.get("type")
            if session.agent == "claude":
                message = row["message"]
                # Local commands and injected context are recorded with the user role.
                content = message.get("content")
                if row.get("isMeta") or (
                    kind == "user"
                    and isinstance(content, str)
                    and content.lstrip().startswith(
                        (
                            "<command-name>",
                            "<local-command-",
                            "<system-reminder>",
                            "<artifact-content-authored-by-others>",
                        )
                    )
                ):
                    continue
                if kind == "assistant" and message.get("stop_reason") == "end_turn":
                    return Evidence("idle", at)
                if kind == "user" or message.get("stop_reason") == "tool_use":
                    return Evidence("working", at)
            elif session.agent == "agy":
                if kind == "USER_INPUT":
                    return Evidence("working", at)
                if kind == "PLANNER_RESPONSE" and row.get("status") == "DONE":
                    return Evidence("idle", at)
            else:
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    continue
                event = payload.get("type")
                if kind == "event_msg":
                    if event in ("task_complete", "turn_aborted"):
                        return Evidence("idle" if event == "task_complete" else "interrupted", at)
                    if event in ("task_started", "user_message"):
                        return Evidence("working", at)
                if kind == "response_item" and event == "function_call_output":
                    output = payload.get("output")
                    if (
                        isinstance(output, str)
                        and re.search(
                            r"(?im)^(?:process |script )?running with (?:session|cell) id ", output
                        )
                        and (prompt := local_prompt(output))
                    ):
                        return Evidence("working", at, prompt)
                    return Evidence("working", at)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
        pass
    return Evidence()


class Processes:
    """Use process ancestry for wait evidence, never for routing messages."""

    def __init__(self):
        self.rows: dict[int, tuple[int, str, str]] = {}
        try:
            for line in run("ps", "-axo", "pid=,ppid=,stat=,comm=").splitlines():
                parts = line.split(None, 3)
                if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit():
                    self.rows[int(parts[0])] = (int(parts[1]), parts[2], Path(parts[3]).name)
        except (ValueError, OSError):
            pass

    def children(self, pid: int) -> set[str]:
        names = set()
        for parent, _, name in self.rows.values():
            if name not in {
                "ssh",
                "sudo",
                "ssh-askpass",
                "pinentry",
                "pinentry-mac",
                "pinentry-gtk-2",
            }:
                continue
            for _ in range(32):
                if parent == pid:
                    names.add(name)
                    break
                if parent not in self.rows or self.rows[parent][2] in {"claude", "codex", "agy"}:
                    break
                parent = self.rows[parent][0]
        return names

    def open_logs(self, ids: set[str]) -> dict[str, tuple[Path, int]]:
        """A helper can share its parent's PID. It never inherits the parent's screen."""
        if not ids:
            return {}
        try:
            files = run("lsof", "-nP", "-c", "codex", "-Fpn", ok=(0, 1))
        except (ValueError, OSError):
            return {}
        matches: dict[str, set[tuple[Path, int]]] = {}
        pid = None
        for line in files.splitlines():
            if line.startswith("p"):
                pid = int(line[1:]) if line[1:].isdigit() else None
            elif pid and line.startswith("n/") and line.endswith(".jsonl"):
                path = Path(line[1:])
                sid = "codex/" + path.stem[-36:]
                if (
                    sid in ids
                    and path.name.startswith("rollout-")
                    and path.is_relative_to(transcripts.base_path("codex"))
                ):
                    matches.setdefault(sid, set()).add((path, pid))
        return {sid: pair.pop() for sid, pair in matches.items() if len(pair) == 1}


def codex_path(uid: str, at: float) -> Path | None:
    if not uuid(uid):
        return None
    base = transcripts.base_path("codex")
    day = datetime.fromtimestamp(at).strftime("%Y/%m/%d")
    candidates = list((base / day).glob(f"rollout-*-{uid}.jsonl"))
    if not candidates:
        candidates = list(base.glob(f"*/*/*/rollout-*-{uid}.jsonl"))
    return candidates[0] if len(candidates) == 1 else None


def helpers(
    inbox: Decisions, known: set[tuple[str, str]], processes: Processes
) -> Iterator[tuple[Live, Path]]:
    with database() as db:
        rows = db.execute("""SELECT l.root,p.* FROM participants p JOIN launches l ON l.id=p.start
                         WHERE p.session IS NOT l.session ORDER BY p.seen DESC""").fetchall()
    selected: dict[tuple[str, str], sqlite3.Row] = {}
    for row in rows:
        key = (Path(row["root"]).name, row["session"])
        if key not in known and inbox.allowed(row):
            selected.setdefault(key, row)
    opened = processes.open_logs({sid for _, sid in selected if sid.startswith("codex/")})
    for (_, sid), row in selected.items():
        agent, _, uid = sid.partition("/")
        if agent not in ("claude", "codex", "agy") or not uuid(uid):
            continue
        root = Path(row["root"])
        path, pid = opened.get(sid, (None, None))
        state = (
            row["state"]
            if row["state"] in ("working", "idle", "needs_input", "interrupted", "failed")
            else "unknown"
        )
        if row["state"] == "ended":
            state = "idle"
        yield Live(agent, uid, root, "", state, timestamp(row["seen"]), path, pid), root


def terminal_activity(session: Live) -> str | None:
    """A stale busy flag needs corroboration. This observation never grants input access."""
    tab = session.terminal
    if not tab:
        return None
    try:
        view = (cmux if tab.adapter == "cmux" else herdr).screen(session)
        if choice_visible(view):
            return None
        if re.search(r"(?i)\besc (?:to )?(?:interrupt|stop|cancel)\b", view):
            return "working"
        if tab.adapter == "cmux":
            if cmux.idle_prompt(session, view):
                return "idle"
        elif visible_prompt(session.agent, view) == "" or (
            session.agent == "agy" and cmux.agy_prompt_empty(view)
        ):
            return "idle"
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def classify(
    session: Live, log: Evidence, processes: Processes, reason: dict, *, observer: bool = False
) -> tuple[str, str]:
    """New observations supersede cached lifecycle flags. Missing evidence is explicit."""
    if reason:
        return "waiting_for_user", reason["waiting_for"]
    state = session.state
    pid = session.pid
    if pid and processes.rows:
        if pid not in processes.rows or processes.rows[pid][1].startswith("Z"):
            return "blocked", "agent process exited"
        if processes.rows[pid][1].startswith("T"):
            return "blocked", "agent process suspended"
    latest = seconds(session.updated)
    recent = max(latest, log.at)
    stale = bool(recent and time.time() - recent > ACTIVITY_WINDOW)
    if (
        log.state
        and log.at >= latest
        and not session.loaded
        and not (session.state == "idle" and log.state == "working" and (not latest or stale))
    ):
        state = log.state
    if state == "idle":
        return "finished", "turn complete"
    if state in ("failed", "interrupted"):
        return "blocked", state
    if state == "working":
        if pid and processes.children(pid) & {"ssh", "sudo"}:
            return "working", "external command running"
        if stale and not session.loaded:
            activity = terminal_activity(session)
            if activity == "idle" and log.state == "idle":
                return "finished", "turn complete"
            if activity != "working":
                return (
                    "blocked",
                    "helper activity unconfirmed" if observer else "activity unconfirmed",
                )
        return "working", "turn in progress"
    return "blocked", "no current activity signal"


def age_waits(roots: dict[str, Path], items: list[dict], checked: set[tuple[str, str]]) -> None:
    """Keep only a prompt fingerprint and times. A repeated prompt starts a new wait after clear."""
    now = time.time()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM input_waits WHERE seen<? OR since>?", (now - 86400, now))
        active = set()
        for item in items:
            if item["kind"] != "input":
                if item.get("created_at"):
                    item["age_seconds"] = max(0, int(now - seconds(item["created_at"])))
                continue
            key = (str(roots[item["project"]]), item["session_id"])
            active.add(key)
            fingerprint = hashlib.sha256(
                json.dumps([item.get(k) for k in ("waiting_for", "question", "options")]).encode()
            ).hexdigest()
            since = db.execute(
                """INSERT INTO input_waits VALUES(?,?,?,?,?)
            ON CONFLICT(root,session) DO UPDATE SET fingerprint=excluded.fingerprint,
            since=CASE WHEN fingerprint=excluded.fingerprint THEN since ELSE excluded.since END,
            seen=excluded.seen RETURNING since""",
                (*key, fingerprint, now, now),
            ).fetchone()[0]
            item.update(
                created_at=timestamp(since),
                age_seconds=max(0, int(now - since)),
                age_basis="first_observed",
            )
        db.executemany("DELETE FROM input_waits WHERE root=? AND session=?", checked - active)


def draft(session: Live) -> bool:
    """Check for text blocking a delivery without attributing an automatic nudge to the user."""
    tab = session.terminal
    if not tab:
        return False
    try:
        if tab.adapter == "herdr":
            view = herdr.prompt_view(session)
            if choice_visible(view):
                return False
            value = visible_prompt(session.agent, view)
            if session.agent == "agy":
                return bool(value and not cmux.agy_prompt_empty(view))
            if session.agent == "claude":
                field = cmux.claude_composer(view)
                return bool(field and field[0] and field[0] != cmux.NUDGE)
            return bool(value and value not in ("Ask Codex to do anything", cmux.NUDGE))
        info = cmux.input_state(session)
        if (
            info.get("state") != "draft"
            or cmux.dialog(info)
            or not cmux.confirmed_agent(session, info)
        ):
            return False
        if session.agent == "codex":
            value = info.get("workspace_id") and composer.read(tab.target, info["workspace_id"])
            return bool(value and value != cmux.NUDGE)
        if session.agent == "claude":
            field = cmux.claude_composer(run("cmux", "read-screen", "--surface", tab.target))
            return bool(field and field[0] and field[0] != cmux.NUDGE)
        view = run("cmux", "read-screen", "--surface", tab.target)
        value = visible_prompt(session.agent, view)
        return bool(value and value != cmux.NUDGE and not cmux.agy_prompt_empty(view))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def local_reason(session: Live, log: Evidence, processes: Processes) -> dict:
    pid = session.pid
    children = processes.children(pid) if pid else set()
    if children & {"ssh-askpass", "pinentry", "pinentry-mac", "pinentry-gtk-2"}:
        return {
            "waiting_for": "local authentication",
            "needs_local_presence": True,
            "source": "process",
        }
    if (
        log.prompt
        and (children or time.time() - log.at < 120)
        and (
            session.state not in ("idle", "interrupted", "failed")
            or log.at > seconds(session.updated)
        )
    ):
        return {"waiting_for": log.prompt, "needs_local_presence": True, "source": "transcript"}
    return {}


def roster(rows: dict[tuple[str, str], dict], items: list[dict]) -> dict:
    """Keep delivery follow-ups and alert history separate from actual human requests."""
    for item in items:
        key = item["project"], item["session_id"]
        kind = item["kind"]
        if not (
            kind in ("permission", "input")
            or item.get("blocked_by") == "draft"
            or (kind == "decision" and item["status"] == "open")
        ):
            continue
        row = rows.setdefault(
            key, {"project": key[0], "session_id": key[1], "observation_only": True}
        )
        if row.get("observation_only"):
            item["observation_only"] = True
        if row.get("age_seconds", -1) <= item["age_seconds"]:
            row.update(
                state="waiting_for_user",
                reason=item.get("blocked_by") or item.get("waiting_for") or kind,
                age_seconds=item["age_seconds"],
                since=item["created_at"],
                needs_local_presence=item.get("needs_local_presence", False),
            )
    order = {"waiting_for_user": 0, "blocked": 1, "working": 2, "finished": 3}
    sessions = sorted(
        rows.values(), key=lambda r: (order[r["state"]], -r.get("age_seconds", 0), r["session_id"])
    )
    return {
        "sessions": sessions,
        "session_count": len(sessions),
        "session_counts": dict(Counter(r["state"] for r in sessions)),
        "checked_at": timestamp(),
    }

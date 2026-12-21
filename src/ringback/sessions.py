"""Combine native sessions with one optional terminal adapter behind the same tools."""

import json
import shutil
from dataclasses import replace
from pathlib import Path

from . import cmux, codex, herdr, hooks, transcripts
from .backend import Adapter, Live, State, project_root, timestamp, uuid
from .direct import Direct
from .local import run

CLAUDE_STATES: dict[str, State] = {
    "idle": "idle",
    "busy": "working",
    "waiting": "needs_input",
    "working": "working",
    "blocked": "needs_input",
    "done": "idle",
    "failed": "failed",
}


def claude_sessions() -> list[Live]:
    if not shutil.which("claude"):
        return []
    rows = json.loads(run("claude", "agents", "--json"))
    results = []
    for row in rows:
        uid = uuid(row.get("sessionId"))
        if not uid or not row.get("cwd") or not Path(row["cwd"]).is_absolute():
            continue
        state = CLAUDE_STATES.get(row.get("state") or row.get("status"), "unknown")
        if row.get("status") == "waiting":
            state = "needs_input"
        results.append(
            Live(
                "claude",
                uid,
                Path(row["cwd"]).resolve(),
                row.get("name") or "Claude Code",
                state,
                timestamp(row["startedAt"] / 1000),
                pid=row.get("pid"),
            )
        )
    return results


def discover(adapter: Adapter | None) -> tuple[list[Live], list[str]]:
    """Optional integrations may be offline. Never block access to server-owned jobs."""
    sources = {"Claude Code": claude_sessions, "Codex": codex.discover}
    if adapter == "cmux":
        sources["cmux"] = cmux.discover
    if adapter == "herdr":
        sources["Herdr"] = herdr.discover
    results: dict[str, Live] = {}
    warnings = []
    ambiguous = set()
    for name, load in sources.items():
        try:
            rows = load()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            warnings.append(f"Cannot list {name} sessions. Check the local CLI and connection.")
            continue
        for row in rows:
            if row.terminal and row.pid:
                native = next(
                    (
                        s
                        for s in results.values()
                        if s.agent == row.agent and s.pid == row.pid and s.cwd == row.cwd
                    ),
                    None,
                )
                if native:
                    row = replace(row, uid=native.uid)
            previous = results.get(row.id)
            if previous:
                if previous.cwd != row.cwd or previous.terminal or not row.terminal:
                    ambiguous.add(row.id)
                    continue
                state = previous.state if previous.state != "unknown" else row.state
                if row.state == "needs_input":
                    state = "needs_input"
                row = replace(
                    previous,
                    terminal=row.terminal,
                    transcript=row.transcript,
                    title=row.title or previous.title,
                    state=state,
                    updated=row.updated or previous.updated,
                )
            results[row.id] = row
    if ambiguous:
        warnings.append("Skipped ambiguous sessions with duplicate IDs or conflicting directories.")
        for key in ambiguous:
            results.pop(key)
    return list(results.values()), warnings


class Sessions:
    def __init__(self, roots: dict[str, Path], adapter: Adapter | None = None):
        self.roots = roots
        self.adapter = adapter
        self.direct = Direct(roots)

    def external(self) -> tuple[dict[str, tuple[Live, Path]], list[str]]:
        rows, warnings = discover(self.adapter)
        pids, managed = self.direct.identities()
        results = {}
        for row in rows + hooks.discover():
            if row.pid in pids or (row.agent, row.uid) in managed:
                continue
            root = project_root(self.roots, row.cwd)
            if root and root.resolve() == root and root.is_dir():
                results.setdefault(row.id, (row, root))
        return results, warnings

    def resolve(self, session_id: str) -> tuple[Live, Path]:
        rows, _ = self.external()
        if session_id not in rows:
            raise ValueError("No matching session in the selected projects. Refresh list_sessions.")
        return rows[session_id]

    def list_sessions(self, previews: bool) -> tuple[list[dict], list[str]]:
        live, warnings = self.external()
        rows = self.direct.list_sessions(previews)
        if previews:
            logs = transcripts.claude_logs(
                {s.uid for s, _ in live.values() if s.agent == "claude" and not s.transcript}
            )
        for session, root in live.values():
            row = describe(session, root)
            if previews:
                if session.agent == "claude" and not session.transcript:
                    session = replace(session, transcript=logs.get(session.uid))
                try:
                    replies = recent(session, 1, 220)
                except ValueError:
                    replies = []
                if replies:
                    row["latest"] = replies[-1]
            rows.append(row)
        rows.sort(key=lambda item: item.get("updated") or "", reverse=True)
        rows.sort(key=lambda item: item["state"] != "needs_input")
        return rows, warnings

    def read(self, session_id: str, count: int, screen: bool, message_id: str | None) -> dict:
        if self.direct.owns(session_id):
            return self.direct.read(session_id, count, screen, message_id)
        session, root = self.resolve(session_id)
        result = describe(session, root)
        if session.agent == "claude" and not session.transcript:
            path = transcripts.claude_logs({session.uid}).get(session.uid)
            session = replace(session, transcript=path)
        result["replies"] = recent(session, count, 3000)
        if message_id:
            result.update(cmux.delivery(session, message_id))
        if screen and session.terminal:
            result["screen"] = (
                cmux.screen(session)
                if session.terminal.adapter == "cmux"
                else herdr.screen(session)
            )
        return result

    def send(self, session_id: str, text: str) -> dict:
        if self.direct.owns(session_id):
            return self.direct.send(session_id, text)
        session, _ = self.resolve(session_id)
        if not session.can_send:
            raise ValueError(
                "This session cannot accept a message. Check its state and terminal adapter."
            )
        if session.loaded:
            return codex.message(session, text)
        if session.terminal and session.terminal.adapter == "cmux":
            return cmux.message(session, text)
        return herdr.message(session, text)

    def interrupt(self, session_id: str) -> dict:
        if self.direct.owns(session_id):
            return self.direct.interrupt(session_id)
        session, _ = self.resolve(session_id)
        if not session.can_interrupt:
            raise ValueError("This session has no interruptible turn.")
        if session.loaded:
            return codex.interrupt(session)
        if session.terminal and session.terminal.adapter == "cmux":
            return cmux.interrupt(session)
        return herdr.interrupt(session)


def describe(session: Live, root: Path) -> dict:
    row = session.summary(root)
    if session.terminal and session.terminal.adapter == "cmux":
        cmux.capabilities(session, row)
    return row


def recent(session: Live, count: int, chars: int) -> list[dict]:
    if session.loaded:
        return codex.replies(session, count, chars)
    replies = transcripts.recent_replies(session, count, chars)
    if not replies and session.terminal and session.terminal.adapter == "herdr":
        text = herdr.screen(session, 24 * count, visible=False).strip()
        if text:
            return [{"source": "terminal", "text": text[-chars:], "truncated": len(text) > chars}]
    return replies

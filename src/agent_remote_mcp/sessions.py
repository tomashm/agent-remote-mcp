"""Combine native sessions with one optional terminal adapter behind the same tools."""

import json
import re
import shutil
import threading
from dataclasses import replace
from pathlib import Path

from . import cmux, codex, herdr, hooks, placement, recovery, transcripts
from .backend import (
    Adapter,
    Agent,
    BindTerminal,
    DeliveryUnconfirmed,
    Live,
    NotIdle,
    Startup,
    State,
    choice_visible,
    project_root,
    startup_prompt,
    timestamp,
    uuid,
    visible_prompt,
)
from .direct import Direct
from .local import diagnostic, run
from .projects import get_project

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


def merge_reports(rows: list[Live], roots: dict[str, Path] | None) -> Live | None:
    """Combine reports for one exact agent and conversation inside one project."""
    native = [r for r in rows if not r.terminal]
    terminals = [r for r in rows if r.terminal]
    if roots and len(terminals) == 1:
        terminal = cmux.anchored_session(terminals[0], roots, native)
        if not terminal.terminal:
            return terminal
        terminals = [terminal]
        rows = native + terminals
    if len(rows) == 1:
        return rows[0]
    directories = {row.cwd for row in rows}
    if len(directories) > 1:
        # Native CLIs often report the launch directory, terminals the current one.
        if roots is None:  # --live discovers repositories before roots are configured.
            projects = {
                next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), None)
                for cwd in directories
            }
        else:
            projects = {project_root(roots, cwd) for cwd in directories}
        if None in projects or len(projects) != 1:
            return None

    pids = {r.pid for r in native if r.pid}
    if pids and any(r.pid for r in terminals):
        terminals = [r for r in terminals if r.pid in pids]

    # A conversation may be open on multiple live surfaces. Never pick one by age.
    if len({r.terminal.target for r in terminals if r.terminal}) != 1:
        if native:
            return max(native, key=lambda r: r.updated or "")
        return replace(rows[0], terminal=None, transcript=None, state="unknown")

    terminal = max(terminals, key=lambda r: r.updated or "")
    if not native:
        return terminal
    session = max(native, key=lambda r: (r.pid == terminal.pid, r.updated or ""))
    state = session.state
    if state == "unknown" or terminal.state == "needs_input":
        state = terminal.state
    return replace(
        session,
        terminal=terminal.terminal,
        codex_started=terminal.codex_started,
        pid=session.pid or terminal.pid,
        transcript=terminal.transcript or session.transcript,
        title=terminal.title or session.title,
        state=state,
        updated=terminal.updated or session.updated,
    )


def discover(
    adapter: Adapter | None, roots: dict[str, Path] | None = None
) -> tuple[list[Live], list[str]]:
    """Optional integrations may be offline. Never block access to server-owned jobs."""
    sources = {"Claude Code": claude_sessions, "Codex": codex.discover}
    if adapter == "cmux":
        sources["cmux"] = cmux.discover
    if adapter == "herdr":
        sources["Herdr"] = herdr.discover
    groups: dict[str, list[Live]] = {}
    warnings = []
    for name, load in sources.items():
        try:
            rows = load()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            warnings.append(f"Cannot list {name} sessions. Check the local CLI and connection.")
            continue
        for row in rows:
            # Only Herdr's synthetic IDs need a native identity from the foreground PID.
            if row.terminal and row.terminal.adapter == "herdr" and row.pid:
                matches = {
                    s.uid
                    for group in groups.values()
                    for s in group
                    if not s.terminal
                    and s.agent == row.agent
                    and s.pid == row.pid
                    and s.cwd == row.cwd
                }
                if len(matches) == 1:
                    row = replace(row, uid=matches.pop())
            groups.setdefault(row.id, []).append(row)

    results = []
    conflict = False
    for group in groups.values():
        session = merge_reports(group, roots)
        if session is not None:
            results.append(session)
        elif roots is None or any(project_root(roots, r.cwd) for r in group):
            conflict = True
            diagnostic(
                group[0], "discovery", "Conflicting project reports without a verified launch."
            )
    if conflict:
        warnings.append("Skipped session IDs reported in conflicting projects.")
    return results, warnings


class Sessions:
    def __init__(self, roots: dict[str, Path], adapter: Adapter | None = None):
        self.roots = roots
        self.adapter = adapter
        self.direct = Direct(roots)
        self._command_lock = threading.Lock()

    def spawn(
        self,
        project: str,
        agent: Agent,
        task: str,
        *,
        bind: BindTerminal | None = None,
        parent_session_id: str | None = None,
        mission: tuple[str, ...] = (),
    ) -> dict:
        root = get_project(self.roots, project)
        if self.direct.closed:
            raise ValueError("The server is shutting down.")
        flags = self.direct.spawn_args.get(agent, ())
        # Herdr can expose a native conversation ID only after merging by foreground PID.
        live_rows = (
            discover("herdr", self.roots)[0]
            if self.adapter == "herdr" and (parent_session_id or mission)
            else None
        )
        dest = (
            placement.choose(self.adapter, root, self.roots, parent_session_id, mission, live_rows)
            if self.adapter
            else None
        )
        if self.adapter == "cmux" and dest:
            session = cmux.spawn(root, agent, task, flags, self.roots, bind, dest.id)
            if isinstance(session, Startup):
                return dest.receipt(session.summary(agent, project))
            if session is not None:
                return dest.receipt(launched(session, root))
        elif self.adapter == "herdr" and dest and dest.reason != "offline":
            address = herdr.spawn(root, agent, task, flags, bind, dest.id)
            if isinstance(address, Startup):
                return dest.receipt(address.summary(agent, project))
            live, _ = self.external()
            for session, owner in live.values():
                if (
                    session.terminal
                    and (session.terminal.target, session.terminal.terminal_id) == address
                    and session.agent == agent
                    and owner == root
                ):
                    return dest.receipt(launched(session, root))
            return dest.receipt(
                Startup(address[0], True, None, "submitted").summary(agent, project)
            )
        return placement.Destination(None, "background").receipt(
            self.direct.spawn(root, agent, task)
        )

    def external(self) -> tuple[dict[str, tuple[Live, Path]], list[str]]:
        rows, warnings = discover(self.adapter, self.roots)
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

    def read(
        self,
        session_id: str,
        count: int,
        screen: bool,
        message_id: str | None,
        *,
        polling: bool = False,
    ) -> dict:
        if self.direct.owns(session_id):
            return self.direct.read(session_id, count, screen, None if polling else message_id)
        session, root = self.resolve(session_id)
        result = describe(session, root, recover=False)
        if session.agent == "claude" and not session.transcript:
            path = transcripts.claude_logs({session.uid}).get(session.uid)
            session = replace(session, transcript=path)
        missing_replies = False
        try:
            result["replies"] = recent(session, count, 3000)
        except (OSError, ValueError, TypeError, KeyError):
            if not session.terminal:
                raise
            result["replies"] = []
            missing_replies = True
        if message_id:
            try:
                result.update(cmux.delivery(session, message_id))
            except cmux.InboxUnavailable:
                if not polling:
                    raise
        if (
            screen
            or session.state == "unknown"
            or missing_replies
            or (not polling and result.get("delivery") in ("queued", "unknown", "failed"))
        ):
            recovery.apply(session, result, reveal=screen)
            if missing_replies:
                result["recovery"]["attempts"].insert(0, "native replies unavailable")
        return result

    def send(
        self,
        session_id: str,
        text: str,
        *,
        idle_in: Path | None = None,
        expected: Live | None = None,
    ) -> dict:
        if idle_in and (self.direct.owns(session_id) or text.startswith("/")):
            raise ValueError("Expected an idle external agent.")
        # Match a CLI command token, leaving paths like /src/main.py as ordinary text.
        if re.match(r"^/[\w-][\w.:-]*(?=\s|$)", text):
            if not text.isprintable():
                raise ValueError("Slash commands require a single line of printable text.")
            with self._command_lock:
                return self._slash_command(session_id, text.rstrip())
        if self.direct.owns(session_id):
            return self.direct.send(session_id, text)
        session, root = self.resolve(session_id)
        if idle_in:
            if expected and session != expected:
                raise NotIdle("The original recipient changed before delivery.")
            if root != idle_in:
                raise ValueError("The selected agent must be in the same project.")
            status = describe(session, root)
            if session.state != "idle" or status["state"] != "idle" or not status["can_send"]:
                raise NotIdle("The selected agent must be idle in the same project.")
        if session.state == "unknown" and session.terminal:
            status = describe(session, root)
            if status["state"] == "needs_input":
                raise ValueError(
                    "Not delivered. The terminal is waiting for user input. Check what_needs_me."
                )
            if not status["can_send"]:
                raise ValueError("Not delivered. " + status["recovery"]["next_step"])
        if not session.can_send:
            raise ValueError(
                "Not delivered. This session cannot accept a message. Check its state and terminal adapter."
            )
        try:
            if session.loaded:
                try:
                    result = codex.message(session, text)
                except (OSError, ValueError) as exc:
                    raise DeliveryUnconfirmed(
                        "Native queue unconfirmed. Never replay the task."
                    ) from exc
            elif session.terminal and session.terminal.adapter == "cmux":
                with self._command_lock:
                    result = (
                        cmux.message(session, text, idle_only=True)
                        if idle_in
                        else cmux.message(session, text)
                    )
            else:
                result = herdr.message(session, text)
        except DeliveryUnconfirmed as exc:
            result = {"session_id": session.id, "delivery": "unknown", "delivery_note": str(exc)}
            diagnostic(session, "delivery", "No verified receipt. Do not replay.")
        except (ValueError, OSError):
            diagnostic(
                session, "delivery", "Adapter could not confirm the recipient or accept input."
            )
            raise
        if result["delivery"] not in ("read", "delivered") and not result.get("_activity"):
            report, _ = recovery.inspect(session)
            report["attempts"].insert(0, "native queue" if session.loaded else "agent delivery")
            result["recovery"] = report
        return {
            **result,
            "_root": root,
            "_target": session.terminal.target if session.terminal else None,
        }

    def retry_wake(self, session_id: str, root: Path, target: str, original: str) -> dict:
        with self._command_lock:
            session, owner = self.resolve(session_id)
            if (
                owner != root
                or not session.terminal
                or session.terminal.adapter != "cmux"
                or session.terminal.target != target
                or not session.can_send
            ):
                raise ValueError("Cannot verify the original recipient. No input sent.")
            # confirm checks the return address and only wakes a still-queued message.
            return cmux.confirm(session, original, idle_only=True)

    def _slash_command(self, session_id: str, text: str) -> dict:
        if self.direct.owns(session_id):
            raise ValueError("Slash commands require an interactive cmux or Herdr session.")
        session, _ = self.resolve(session_id)
        terminal = session.terminal
        if (
            not terminal
            or not terminal.can_prompt
            or not session.can_send
            or session.state != "idle"
        ):
            raise ValueError("Slash commands require an idle, interactive cmux or Herdr session.")
        delivery = "slash command submitted"
        if terminal.adapter == "cmux":
            warning = cmux.slash_command(session, text)
            if warning:
                delivery += ". " + warning
        else:
            herdr.slash_command(session, text)
        return {"session_id": session.id, "delivery": delivery}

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


def launched(session: Live, root: Path) -> dict:
    row = describe(session, root)
    if row["state"] == "needs_input":
        try:
            screen = (
                cmux.screen(session)
                if session.terminal and session.terminal.adapter == "cmux"
                else herdr.screen(session)
            )
            reason = startup_prompt(screen)
        except (OSError, ValueError):
            reason = None
        row["waiting_for"] = reason or "local input"
    return {**row, "launch_id": session.id, "_pid": session.pid}


def describe(session: Live, root: Path, *, recover: bool = True) -> dict:
    row = session.summary(root)
    if session.terminal and session.terminal.adapter == "cmux":
        cmux.capabilities(session, row)
    elif session.terminal and herdr.waiting(session):
        row.update(state="needs_input", can_send=False, can_interrupt=False)
    if recover and session.state == "unknown":
        recovery.apply(session, row)
    return row


def recent(session: Live, count: int, chars: int) -> list[dict]:
    if session.loaded:
        return codex.replies(session, count, chars)
    replies = transcripts.recent_replies(session, count, chars)
    if not replies and session.terminal and session.terminal.adapter == "herdr":
        text = herdr.screen(session, 24 * count, visible=False).strip()
        if visible_prompt(session.agent, text) and not choice_visible(text):
            return []
        if text:
            return [{"source": "terminal", "text": text[-chars:], "truncated": len(text) > chars}]
    return replies

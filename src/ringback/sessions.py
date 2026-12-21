"""Join cmux's live terminals to the hooks used by agent-msg."""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from .local import cmux, rpc, run

type Agent = Literal["claude", "codex", "agy"]
type State = Literal["working", "idle", "needs_input", "unknown"]

AGENTS: dict[str, Agent] = {
    "claude": "claude",
    "codex": "codex",
    "antigravity": "agy",
    "agy": "agy",
}


@dataclass(frozen=True)
class Session:
    uid: str
    agent: Agent
    project: str
    directory: str
    title: str
    workspace: str
    surface: str
    state: State
    updated: str
    transcript: Path | None

    @property
    def short(self) -> str:
        digits = self.uid.replace("-", "")
        return digits[-8:] if self.agent == "codex" else digits[:8]

    def summary(self) -> dict:
        return {
            "id": self.short,
            "agent": self.agent,
            "project": self.project,
            "directory": self.directory,
            "workspace": self.workspace,
            "title": self.title,
            "state": self.state,
            "updated": self.updated,
        }


def state(row: dict[str, Any]) -> State:
    lifecycle = row.get("agent_lifecycle")
    if lifecycle == "needsInput" or row.get("runtime_status") == "needsInput":
        return "needs_input"
    if row["agent"] in ("antigravity", "agy"):
        path = Path.home() / ".cache/agent-msg/agy" / f"{row['surface_id']}.json"
        try:
            busy = json.loads(path.read_bytes())["busy"]
            if isinstance(busy, bool):
                return "working" if busy else "idle"
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return "unknown"
    if lifecycle == "running":
        return "working"
    if lifecycle in ("idle", "backgroundWorkPending"):
        return "idle"
    return "unknown"


def active_rows() -> list[dict]:
    rows = cmux("sessions", "list", "--json", "--all")["sessions"]
    rows.sort(
        key=lambda s: (bool(s.get("active_for_surface")), s.get("started_at") or ""), reverse=True
    )
    tree = cmux("tree", "--all", "--json", "--id-format", "uuids")
    tabs = {
        tab["id"]: (ws, tab)
        for window in tree["windows"]
        for ws in window["workspaces"]
        for pane in ws["panes"]
        for tab in pane["surfaces"]
        if tab["type"] == "terminal"
    }
    found = {}
    for row in rows:
        surface = row.get("surface_id")
        if not row.get("stored_pid_exists") or surface not in tabs or surface in found:
            continue
        ws, tab = tabs[surface]
        found[surface] = {**row, "workspace": ws.get("title"), "title": tab.get("title")}
    return list(found.values())


def sessions(roots: dict[str, Path]) -> list[Session]:
    ordered = sorted(roots.values(), key=lambda p: len(p.parts), reverse=True)
    live = []
    for row in active_rows():
        agent = AGENTS.get(row["agent"])
        if not agent or not row.get("cwd"):
            continue
        cwd = Path(row["cwd"]).expanduser().resolve()
        root = next(
            (r for r in ordered if r == cwd or ((r / ".git").exists() and cwd.is_relative_to(r))),
            None,
        )
        if not root:
            continue
        try:
            uid = str(UUID(row["session_id"]))
            UUID(row["surface_id"])
        except (ValueError, TypeError, AttributeError, KeyError):
            continue
        live.append(
            Session(
                uid=uid,
                agent=agent,
                project=root.name,
                directory=str(cwd.relative_to(root)),
                title=(row.get("title") or "")[:100],
                workspace=(row.get("workspace") or "")[:100],
                surface=row["surface_id"],
                state=state(row),
                updated=row.get("updated_at") or "",
                transcript=Path(row["transcript_path"]) if row.get("transcript_path") else None,
            )
        )
    live.sort(key=lambda s: s.updated, reverse=True)
    live.sort(key=lambda s: s.state != "needs_input")
    return live


def find_session(roots: dict[str, Path], session_id: str, *, allow_launch: bool = False) -> Session:
    matches = [
        s
        for s in sessions(roots)
        if session_id.lower() in (s.uid, s.short)
        or (allow_launch and session_id.lower() == s.surface.lower())
    ]
    if len(matches) != 1:
        raise ValueError("No unique live session with this ID. Use list_sessions for current IDs.")
    return matches[0]


def visible_text(agent: Agent, row: dict) -> str:
    if agent == "agy":
        return row.get("content", "") if row.get("type") == "PLANNER_RESPONSE" else ""
    if agent == "claude":
        if row.get("type") != "assistant" or row.get("isSidechain"):
            return ""
        message = row.get("message", {})
        kind = "text"
    else:
        message = row.get("payload", {})
        if row.get("type") != "response_item" or message.get("type") != "message":
            return ""
        kind = "output_text"
    if message.get("role") != "assistant":
        return ""
    return "\n".join(
        block["text"]
        for block in message.get("content", [])
        if isinstance(block, dict)
        and block.get("type") == kind
        and isinstance(block.get("text"), str)
    )


def recent_replies(session: Session, count: int, chars: int = 3000) -> list[dict]:
    path = session.transcript
    if path is None:
        return []
    home = Path.home()
    base = {
        "claude": home / ".claude/projects",
        "codex": home / ".codex/sessions",
        "agy": home / ".gemini/antigravity-cli/brain",
    }[session.agent]
    try:
        resolved = path.resolve(strict=True)
        if (
            not resolved.is_relative_to(base)
            or resolved.suffix != ".jsonl"
            or session.uid not in str(resolved)
        ):
            return []
        with resolved.open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 512 * 1024))
            lines = stream.read(512 * 1024).splitlines()
    except OSError:
        return []
    replies = []
    for line in reversed(lines):
        try:
            item = json.loads(line)
            text = visible_text(session.agent, item)
        except (ValueError, TypeError, AttributeError):
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        replies.append(
            {
                "time": item.get("timestamp") or item.get("created_at"),
                "text": text[:chars],
                "truncated": len(text) > chars,
            }
        )
        if len(replies) == count:
            break
    return replies[::-1]


def input_state(session: Session) -> dict:
    info = rpc("surface.input_state", surface_id=session.surface)
    if not info.get("terminal") or info.get("surface_id") != session.surface:
        raise ValueError("The live terminal changed. Refresh list_sessions.")
    return info


def agy_prompt_empty(viewport: str) -> bool:
    prompts = re.findall(r"^[ \t]*>(.*)$", viewport, re.MULTILINE)
    if not prompts:
        return False
    last = prompts[-1].strip()
    return not last or bool(re.fullmatch(r"[\w-]+ mode: .*\(shift\+tab to cycle\)", last))


def inspect_session(session: Session, count: int, screen: bool) -> dict:
    info = input_state(session)
    result = session.summary()
    if info.get("waiting_on_human") or info.get("lifecycle") == "needsInput":
        result["state"] = "needs_input"
    result["replies"] = recent_replies(session, count)
    if screen:
        if not info.get("agent"):
            raise ValueError(
                "cmux could not confirm this agent's screen. Read replies without the screen."
            )
        viewport = run("cmux", "read-screen", "--surface", session.surface)
        empty = info.get("state") == "empty"
        if session.agent == "agy" and info.get("state") == "unknown":
            empty = agy_prompt_empty(viewport)
        if not empty and result["state"] != "needs_input":
            raise ValueError(
                "There may be a draft in this terminal. Read replies without the screen."
            )
        result["screen"] = "\n".join(viewport.splitlines()[-24:])[-4000:]
    return result


def message(session: Session, text: str) -> dict:
    if not text.strip() or "\0" in text:
        raise ValueError("A nonempty text message is required.")
    if session.surface == os.environ.get("CMUX_SURFACE_ID"):
        raise ValueError("Cannot message the session hosting this server.")
    input_state(session)
    result = run("agent-msg", session.uid, "-", stdin=text).strip()
    match = re.fullmatch(r"sent ([a-fA-F0-9]{8}) to (.+?): (.+)", result)
    if not match:
        raise ValueError("Delivery unconfirmed. Check the session before sending again.")
    return {"session_id": session.short, "message_id": match[1], "delivery": match[3]}


def delivery(session: Session, message_id: str) -> dict:
    """Only expose replies to this server's message in the specified session."""
    sender = os.environ.get("CMUX_SURFACE_ID")
    if not sender:
        raise ValueError("The server has no cmux inbox. Read the session's recent replies instead.")

    def inbox(surface: str) -> list[dict]:
        return cmux("agent", "inbox", "--json", "--surface", surface, "--limit", "100")["messages"]

    matches = [
        row
        for row in inbox(session.surface)
        if row.get("sender_surface_id") == sender
        and row.get("recipient_surface_id") == session.surface
        and row["id"][:8].lower() == message_id.lower()
    ]
    if len(matches) != 1:
        raise ValueError("No matching outgoing message in this terminal's recent inbox.")
    original = matches[0]
    responses = [
        {"time": row["created_at"], "text": row["body"][:3000]}
        for row in inbox(sender)
        if row.get("sender_surface_id") == session.surface
        and row.get("recipient_surface_id") == sender
        and row.get("in_reply_to") == original["id"]
    ]
    return {"delivery": original["state"], "direct_replies": responses[:3]}


def interrupt(session: Session) -> dict:
    info = input_state(session)
    if (
        session.surface == os.environ.get("CMUX_SURFACE_ID")
        or not info.get("agent")
        or session.state != "working"
        or info.get("lifecycle") != "running"
        or info.get("waiting_on_human")
        or info.get("blocks_typing")
    ):
        raise ValueError("Interrupt requires a working agent with no pending approval.")
    empty = info.get("state") == "empty"
    if session.agent == "agy" and info.get("state") == "unknown":
        empty = agy_prompt_empty(run("cmux", "read-screen", "--surface", session.surface))
    if not empty:
        raise ValueError("Interrupt requires an empty prompt.")
    run("cmux", "send-key", "--surface", session.surface, "escape")
    return {"session_id": session.short, "interrupt_requested": True}

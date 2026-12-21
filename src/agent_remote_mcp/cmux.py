"""Access existing cmux agents by verified UUID and terminal surface."""

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from .backend import AGENTS, Live, State, Terminal, timestamp, uuid
from .local import cmux, rpc, run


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


def discover() -> list[Live]:
    results = []
    for row in active_rows():
        agent = AGENTS.get(row.get("agent"))
        uid = uuid(row.get("session_id"))
        surface = row["surface_id"]
        if not agent or not uid or not uuid(surface) or not row.get("cwd"):
            continue
        cwd = Path(row["cwd"]).expanduser()
        if not cwd.is_absolute():
            continue
        pid = row.get("pid")
        terminal = Terminal(
            "cmux",
            surface,
            (row.get("workspace") or "")[:100],
            True,
            surface == os.environ.get("CMUX_SURFACE_ID"),
        )
        results.append(
            Live(
                agent=agent,
                uid=uid,
                cwd=cwd.resolve(),
                title=row.get("title") or "",
                state=state(row),
                pid=pid if type(pid) is int and pid > 0 else None,
                updated=row.get("updated_at"),
                terminal=terminal,
                transcript=Path(row["transcript_path"]) if row.get("transcript_path") else None,
            )
        )
    return results


def target(session: Live) -> str:
    if not session.terminal or session.terminal.adapter != "cmux":
        raise ValueError("This session has no cmux terminal.")
    return session.terminal.target


def input_state(session: Live) -> dict:
    info = rpc("surface.input_state", surface_id=target(session))
    if not info.get("terminal") or info.get("surface_id") != target(session):
        raise ValueError("The live terminal changed. Refresh list_sessions.")
    return info


def capabilities(session: Live, summary: dict) -> None:
    """A registered process can outlive the agent in the foreground."""
    try:
        info = input_state(session)
    except ValueError:
        info = {}
    if not info.get("agent"):
        summary["has_screen"] = False
        if not session.loaded:
            summary.update(can_send=False, can_interrupt=False)
        return
    if info.get("waiting_on_human") or info.get("lifecycle") == "needsInput":
        summary.update(state="needs_input", can_send=False, can_interrupt=False)
    elif not session.loaded and (
        info.get("lifecycle") != "running"
        or info.get("blocks_typing")
        or (
            info.get("state") != "empty"
            and not (session.agent == "agy" and info.get("state") == "unknown")
        )
    ):
        summary["can_interrupt"] = False


def agy_prompt_empty(viewport: str) -> bool:
    prompts = re.findall(r"^[ \t]*>(.*)$", viewport, re.MULTILINE)
    if not prompts:
        return False
    last = prompts[-1].strip()
    return not last or bool(re.fullmatch(r"[\w-]+ mode: .*\(shift\+tab to cycle\)", last))


def screen(session: Live) -> str:
    info = input_state(session)
    if not info.get("agent"):
        raise ValueError("cmux could not confirm this agent's screen.")
    viewport = run("cmux", "read-screen", "--surface", target(session))
    empty = info.get("state") == "empty"
    if session.agent == "agy" and info.get("state") == "unknown":
        empty = agy_prompt_empty(viewport)
    if not empty and not info.get("waiting_on_human") and info.get("lifecycle") != "needsInput":
        raise ValueError("There may be a draft in this terminal. Read replies without the screen.")
    return "\n".join(viewport.splitlines()[-24:])[-4000:]


def message(session: Live, text: str) -> dict:
    if not text.strip() or "\0" in text:
        raise ValueError("A nonempty text message is required.")
    if target(session) == os.environ.get("CMUX_SURFACE_ID"):
        raise ValueError("Cannot message the session hosting this server.")
    info = input_state(session)
    if (
        not info.get("agent")
        or info.get("waiting_on_human")
        or info.get("lifecycle") == "needsInput"
    ):
        raise ValueError("cmux cannot confirm an agent ready for a message.")
    # A resumed conversation can be registered on more than one surface.
    address = session.uid
    if session.pid:
        matches = [r for r in discover() if r.id == session.id]
        current = next((r for r in matches if target(r) == target(session)), None)
        if current is None or current.pid not in (None, session.pid):
            raise ValueError("The live terminal changed. Refresh list_sessions.")
        if len(matches) > 1:
            if current.pid is None:
                raise ValueError("Cannot identify a unique process for this conversation.")
            address = target(session)
    if not shutil.which("agent-msg"):
        raw = run("cmux", "agent", "message", target(session), "--json", "--", "-", stdin=text)
        receipt = json.loads(raw)
        if receipt.get("recipient_surface_id") != target(session) or not receipt.get("id"):
            raise ValueError("Delivery unconfirmed. Check the session before sending again.")
        return {
            "session_id": session.id,
            "message_id": receipt["id"][:8],
            "delivery": "Queued in cmux. The recipient's hooks handle delivery.",
        }
    result = run("agent-msg", address, "-", stdin=text).strip()
    match = re.fullmatch(r"sent ([a-fA-F0-9]{8}) to (.+?): (.+)", result)
    if not match:
        raise ValueError("Delivery unconfirmed. Check the session before sending again.")
    return {"session_id": session.id, "message_id": match[1], "delivery": match[3]}


def reply_time(created: object) -> str | None:
    if isinstance(created, str):
        return created
    if isinstance(created, (int, float)) and not isinstance(created, bool):
        try:
            return timestamp(created)
        except (ValueError, OverflowError, OSError):
            return None
    return None


def delivery(session: Live, message_id: str) -> dict:
    """Only expose replies to this server's message in the specified session."""
    sender = os.environ.get("CMUX_SURFACE_ID")
    if not sender:
        raise ValueError("The server has no cmux inbox. Read the session's recent replies instead.")

    def inbox(surface: str) -> list[dict]:
        return cmux("agent", "inbox", "--json", "--surface", surface, "--limit", "100")["messages"]

    matches = [
        row
        for row in inbox(target(session))
        if row.get("sender_surface_id") == sender
        and row.get("recipient_surface_id") == target(session)
        and row["id"][:8].lower() == message_id.lower()
    ]
    if len(matches) != 1:
        raise ValueError("No matching outgoing message in this terminal's recent inbox.")
    original = matches[0]
    responses = [
        {"time": reply_time(row.get("created_at")), "text": row["body"][:3000]}
        for row in inbox(sender)
        if row.get("sender_surface_id") == target(session)
        and row.get("recipient_surface_id") == sender
        and row.get("in_reply_to") == original["id"]
    ]
    return {"delivery": original["state"], "direct_replies": responses[:3]}


def interrupt(session: Live) -> dict:
    info = input_state(session)
    if (
        target(session) == os.environ.get("CMUX_SURFACE_ID")
        or not info.get("agent")
        or session.state != "working"
        or info.get("lifecycle") != "running"
        or info.get("waiting_on_human")
        or info.get("blocks_typing")
    ):
        raise ValueError("Interrupt requires a working agent with no pending approval.")
    empty = info.get("state") == "empty"
    if session.agent == "agy" and info.get("state") == "unknown":
        empty = agy_prompt_empty(run("cmux", "read-screen", "--surface", target(session)))
    if not empty:
        raise ValueError("Interrupt requires an empty prompt.")
    run("cmux", "send-key", "--surface", target(session), "escape")
    return {"session_id": session.id, "interrupt_requested": True}

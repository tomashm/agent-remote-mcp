"""Use Herdr's agent API for existing terminals. Never type into a shell."""

import json
import os
import re
from pathlib import Path

from .backend import AGENTS, Live, State, Terminal, uuid
from .local import run

STATES: dict[str, State] = {
    "idle": "idle",
    "done": "idle",
    "working": "working",
    "blocked": "needs_input",
}


def command(*args: str) -> dict:
    response = json.loads(run("herdr", *args))
    if not isinstance(response, dict) or not isinstance(response.get("result"), dict):
        raise TypeError("Unexpected response from Herdr. Check the terminal before retrying.")
    return response["result"]


def discover() -> list[Live]:
    results = []
    for row in command("agent", "list")["agents"]:
        agent = AGENTS.get((row.get("agent") or "").casefold())
        path = row.get("foreground_cwd") or row.get("cwd")
        terminal_id = row.get("terminal_id") or ""
        pane = row.get("pane_id")
        if not agent or not path or not Path(path).is_absolute() or not pane:
            continue
        if not re.fullmatch(r"term_[\w-]+", terminal_id):
            continue
        state = STATES.get(row.get("agent_status"), "unknown")
        terminal = Terminal(
            "herdr",
            pane,
            row["workspace_id"],
            state == "idle" and row.get("interactive_ready") is True,
            pane == os.environ.get("HERDR_PANE_ID"),
        )
        uid = uuid(row.get("agent_session_id")) or terminal_id
        pid = None
        if uid == terminal_id:
            # Herdr can omit the conversation ID. Match a native process by exact PID only.
            try:
                info = command("pane", "process-info", "--pane", pane)["process_info"]
            except (ValueError, KeyError):
                continue
            foreground = info.get("foreground_process_group_id")
            if isinstance(foreground, int) and foreground > 0:
                pid = foreground
                uid = f"{terminal_id}-{pid}"
            else:
                continue
        results.append(
            Live(
                agent=agent,
                uid=uid,
                cwd=Path(path).resolve(),
                title=row.get("name") or row.get("title") or pane,
                state=state,
                pid=pid,
                terminal=terminal,
            )
        )
    return results


def target(session: Live) -> str:
    if not session.terminal or session.terminal.adapter != "herdr":
        raise ValueError("This session has no Herdr terminal.")
    return session.terminal.target


def screen(session: Live, lines: int = 24, visible: bool = True) -> str:
    source = "visible" if visible else "recent-unwrapped"
    return run(
        "herdr", "agent", "read", target(session), "--source", source, "--lines", str(lines)
    )[-4000:]


def message(session: Live, text: str) -> dict:
    pane = target(session)
    if not session.can_send or session.state != "idle":
        raise ValueError("Herdr must report an idle agent ready for a prompt.")
    # Herdr treats a leading dash as an option even after --.
    command("agent", "prompt", pane, f" {text}" if text.startswith("-") else text)
    return {"session_id": session.id, "delivery": "submitted"}


def interrupt(session: Live) -> dict:
    if not session.can_interrupt:
        raise ValueError("Herdr must report a working agent without a pending prompt.")
    command("agent", "send-keys", target(session), "esc")
    return {"session_id": session.id, "interrupt_requested": True}

"""Use Herdr's agent API for interactive terminals. Never type into a shell."""

import json
import os
import re
import time
from contextlib import suppress
from pathlib import Path
from secrets import token_hex

from .backend import AGENTS, Agent, Live, State, Terminal, choice_visible, uuid, visible_prompt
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


def conversation_id(row: dict) -> str | None:
    ref = row.get("agent_session")
    if isinstance(ref, dict) and ref.get("kind") == "id":
        if AGENTS.get(ref.get("agent")) != AGENTS.get(row.get("agent")):
            return None
        return uuid(ref.get("value"))
    return uuid(row.get("agent_session_id"))


def submit(address: str, text: str) -> dict:
    # Herdr treats a leading dash as an option even after --.
    return command("agent", "prompt", address, f" {text}" if text.startswith("-") else text)


def spawn(
    root: Path, agent: Agent, task: str, extra_args: tuple[str, ...]
) -> tuple[str, str] | None:
    """Return the new pane and agent name. Only fall back before creating a workspace."""
    try:
        if not isinstance(command("workspace", "list").get("workspaces"), list):
            return None
    except (OSError, ValueError, TypeError):
        return None

    name = f"{agent}-{token_hex(5)}"
    try:
        pane = command(
            "workspace", "create", "--cwd", str(root), "--label", root.name, "--no-focus"
        )["root_pane"]
        target_id = pane["pane_id"]
        if (
            not target_id
            or target_id == os.getenv("HERDR_PANE_ID")
            or Path(pane["cwd"]).resolve() != root
        ):
            raise ValueError("Invalid Herdr pane.")
        started = command(
            "agent",
            "start",
            name,
            "--kind",
            agent,
            "--pane",
            target_id,
            "--timeout",
            "12000",
            "--",
            *extra_args,
        )["agent"]
        if (
            started["pane_id"] != target_id
            or started["terminal_id"] != pane["terminal_id"]
            or started["name"] != name
            or AGENTS.get(started["agent"].casefold()) != agent
            or Path(started.get("foreground_cwd") or started["cwd"]).resolve() != root
            or started["interactive_ready"] is not True
            or STATES.get(started["agent_status"]) != "idle"
        ):
            raise ValueError("Herdr could not confirm the new agent.")

        # The unique name follows this agent only. A pane can outlive its occupant.
        row = submit(name, task)["agent"]
        # Codex may report its conversation ID only after the first prompt.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if row.get("agent_status") in ("working", "done", "blocked") and conversation_id(row):
                break
            time.sleep(0.2)
            row = command("agent", "get", name)["agent"]
        return target_id, name
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(
            "Launch unconfirmed. Check the new Herdr workspace for local prompts "
            "and list sessions before retrying."
        ) from exc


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
            state in ("idle", "working") and row.get("interactive_ready") is True,
            pane == os.environ.get("HERDR_PANE_ID"),
        )
        uid = conversation_id(row) or terminal_id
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
    # Herdr can scroll alternate-screen history only while the agent is idle.
    source = "visible" if visible or session.state != "idle" else "recent-unwrapped"
    return run(
        "herdr", "agent", "read", target(session), "--source", source, "--lines", str(lines)
    )[-4000:]


def waiting(session: Live) -> bool:
    if session.state in ("idle", "unknown"):
        with suppress(ValueError):
            return choice_visible(screen(session))
    return False


def slash_command(session: Live, text: str) -> None:
    pane = target(session)
    view = run("herdr", "agent", "read", pane, "--source", "visible", "--format", "ansi")
    # Codex renders a dim suggestion in an otherwise empty input field.
    if session.agent == "codex":
        view = re.sub(r"\x1b\[2m[^\x1b\n]*\x1b\[0m(?=[ \t\r]*$)", "", view, flags=re.MULTILINE)
    if visible_prompt(session.agent, re.sub(r"\x1b\[[0-9;]*m", "", view)) != "":
        raise ValueError("Slash commands require an empty prompt.")
    current = next((s for s in discover() if target(s) == pane), None)
    if (
        not current
        or current.agent != session.agent
        or (current.id != session.id and not (current.pid and current.pid == session.pid))
        or not current.can_send
        or current.state != "idle"
    ):
        raise ValueError("The live terminal changed. Refresh list_sessions.")
    submit(pane, text)


def message(session: Live, text: str) -> dict:
    pane = target(session)
    if not session.can_send or session.state not in ("idle", "working") or waiting(session):
        raise ValueError("Herdr must report an agent ready for a prompt.")
    submit(pane, text)
    return {"session_id": session.id, "delivery": "submitted"}


def interrupt(session: Live) -> dict:
    if not session.can_interrupt:
        raise ValueError("Herdr must report a working agent without a pending prompt.")
    command("agent", "send-keys", target(session), "esc")
    return {"session_id": session.id, "interrupt_requested": True}

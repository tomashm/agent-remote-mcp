"""Use Herdr's agent API for interactive terminals. Never type into a shell."""

import json
import os
import re
import time
from contextlib import suppress
from pathlib import Path
from secrets import token_hex

from .backend import (
    AGENTS,
    Agent,
    BindTerminal,
    DeliveryUnconfirmed,
    Live,
    NotIdle,
    Startup,
    State,
    Terminal,
    choice_visible,
    startup_prompt,
    uuid,
    visible_prompt,
)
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


def submit(address: str, text: str, *, wait: bool = False) -> dict:
    # Herdr treats a leading dash as an option even after --.
    flags = (
        ("--wait", "--until", "working", "--until", "blocked", "--timeout", "5500") if wait else ()
    )
    return command("agent", "prompt", address, f" {text}" if text.startswith("-") else text, *flags)


def spawn(
    root: Path,
    agent: Agent,
    task: str,
    extra_args: tuple[str, ...],
    bind: BindTerminal | None = None,
) -> tuple[str, str] | Startup | None:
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
        if bind:
            bind(target_id, name)
        address = name
        try:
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
        except (OSError, ValueError, TypeError, KeyError):
            # Startup can time out before the name is bound. Only inspect the original pane.
            address = target_id
            try:
                started = command("agent", "get", target_id)["agent"]
            except (OSError, ValueError, TypeError, KeyError):
                return Startup(target_id, False, None, "not_submitted")
        if (
            started["pane_id"] != target_id
            or started["terminal_id"] != pane["terminal_id"]
            or (address == name and started.get("name") != name)
            or AGENTS.get(started["agent"].casefold()) != agent
            or Path(started.get("foreground_cwd") or started["cwd"]).resolve() != root
        ):
            raise ValueError(
                "Herdr could not confirm the new agent. Check list_sessions before retrying."
            )
        if (
            address != name
            or started.get("interactive_ready") is not True
            or STATES.get(started.get("agent_status")) != "idle"
        ):
            reason = "local input" if started.get("agent_status") == "blocked" else None
            with suppress(OSError, ValueError):
                view = run(
                    "herdr", "agent", "read", address, "--source", "visible", "--lines", "24"
                )
                reason = startup_prompt(view) or reason
            return Startup(address, True, reason, "not_submitted")

        # The unique name follows this agent only. A pane can outlive its occupant.
        try:
            row = submit(name, task)["agent"]
        except (OSError, ValueError, TypeError, KeyError):
            return Startup(name, True, None, "unconfirmed")
        # Codex may report its conversation ID only after the first prompt.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if row.get("agent_status") in ("working", "done", "blocked") and conversation_id(row):
                break
            time.sleep(0.2)
            try:
                row = command("agent", "get", name)["agent"]
            except (OSError, ValueError, TypeError, KeyError):
                break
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


def prompt_view(session: Live) -> str:
    view = run("herdr", "agent", "read", target(session), "--source", "visible", "--format", "ansi")
    # Codex renders a dim suggestion in an otherwise empty input field.
    if session.agent == "codex":
        view = re.sub(r"\x1b\[2m[^\x1b\n]*\x1b\[0m(?=[ \t\r]*$)", "", view, flags=re.MULTILINE)
    return re.sub(r"\x1b\[[0-9;]*m", "", view)


def checked_pane(session: Live) -> str:
    pane = target(session)
    current = next((s for s in discover() if target(s) == pane), None)
    if (
        not current
        or current.agent != session.agent
        or (current.id != session.id and not (current.pid and current.pid == session.pid))
    ):
        raise ValueError("Not delivered. The live terminal changed. Refresh list_sessions.")
    if not current.can_send or current.state != session.state:
        raise NotIdle("Not delivered. The live terminal changed. Refresh list_sessions.")
    return pane


def slash_command(session: Live, text: str) -> None:
    if session.state != "idle" or visible_prompt(session.agent, prompt_view(session)) != "":
        raise ValueError("Slash commands require an empty prompt.")
    submit(checked_pane(session), text)


def message(session: Live, text: str) -> dict:
    if not session.can_send or session.state not in ("idle", "working"):
        raise ValueError("Not delivered. Herdr must report an agent ready for a prompt.")
    view = prompt_view(session)
    draft = visible_prompt(session.agent, view)
    if (
        session.agent == "agy"
        and draft
        and re.fullmatch(r"[\w-]+ mode: .*\(shift\+tab to cycle\)", draft)
    ):
        draft = ""
    if choice_visible(view) or draft != "":
        raise NotIdle(
            "Not delivered. Cannot verify an empty Herdr prompt. No input sent. "
            "Check read_session with include_screen=true and preserve any draft."
        )
    pane = checked_pane(session)
    try:
        result = submit(pane, text, wait=session.state == "idle")
    except (OSError, ValueError, TypeError) as exc:
        raise DeliveryUnconfirmed(
            "Delivery unconfirmed. Check the Herdr pane before resending."
        ) from exc
    agent = result.get("agent", {})
    if (
        session.state == "idle"
        and agent.get("pane_id") == pane
        and agent.get("agent_status") in ("working", "blocked")
    ):
        return {
            "session_id": session.id,
            "delivery": "submitted",
            "_activity": True,
            "delivery_note": "Herdr observed new activity. Check the next reply for confirmation.",
        }
    return {
        "session_id": session.id,
        "delivery": "submitted",
        "delivery_note": "Herdr submitted the prompt. Agent pickup is unconfirmed. Check the next reply.",
    }


def interrupt(session: Live) -> dict:
    if not session.can_interrupt:
        raise ValueError("Herdr must report a working agent without a pending prompt.")
    command("agent", "send-keys", target(session), "esc")
    return {"session_id": session.id, "interrupt_requested": True}

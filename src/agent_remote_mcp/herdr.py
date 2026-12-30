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


def interactive(row: dict) -> bool:
    # Clearing a launch alias can remove interactive_ready from a live agent.
    # Keep explicit negative signals authoritative and require a known lifecycle.
    return row.get("interactive_ready", True) is True and STATES.get(row.get("agent_status")) in (
        "idle",
        "working",
    )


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
    workspace_id: str | None = None,
) -> tuple[str, str] | Startup:
    """Bind to the pane and terminal from creation. Never retry a partial launch."""
    # Herdr requires a temporary alias for agent start, even when using IDs.
    alias = f"{agent}-{token_hex(8)}"
    try:
        where = (
            ("tab", "create", "--workspace", workspace_id)
            if workspace_id
            else ("workspace", "create")
        )
        pane = command(*where, "--cwd", str(root), "--no-focus")["root_pane"]
        target_id = pane["pane_id"]
        terminal_id = pane["terminal_id"]
        if (
            not target_id
            or not re.fullmatch(r"term_[\w-]+", terminal_id)
            or target_id == os.getenv("HERDR_PANE_ID")
            or (workspace_id and pane.get("workspace_id") != workspace_id)
            or Path(pane["cwd"]).resolve() != root
        ):
            raise ValueError("Invalid Herdr pane.")
        if bind:
            bind(target_id, terminal_id)

        def verified(row: dict) -> bool:
            return (
                row.get("pane_id") == target_id
                and row.get("terminal_id") == terminal_id
                and AGENTS.get(row.get("agent", "").casefold()) == agent
                and Path(row.get("foreground_cwd") or row["cwd"]).resolve() == root
            )

        ready = True
        try:
            started = command(
                "agent",
                "start",
                alias,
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
            ready = False
            try:
                started = command("agent", "get", target_id)["agent"]
            except (OSError, ValueError, TypeError, KeyError):
                return Startup(target_id, False, None, "not_submitted")
        if not verified(started):
            raise ValueError("Unexpected agent or terminal.")
        ready = ready and started.get("interactive_ready") is True
        if started.get("name") == alias:
            original = conversation_id(started)
            started = command("agent", "get", target_id)["agent"]
            if not verified(started) or (original and conversation_id(started) != original):
                raise ValueError("Terminal changed during startup.")
            if started.get("name") == alias:
                started = command("agent", "rename", target_id, "--clear")["agent"]
                if not verified(started) or (original and conversation_id(started) != original):
                    raise ValueError("Terminal changed during startup.")
        if (
            not ready
            or not interactive(started)
            or STATES.get(started.get("agent_status")) != "idle"
        ):
            reason = "local input" if started.get("agent_status") == "blocked" else None
            with suppress(OSError, ValueError):
                view = run(
                    "herdr", "agent", "read", target_id, "--source", "visible", "--lines", "24"
                )
                reason = startup_prompt(view) or reason
            return Startup(target_id, True, reason, "not_submitted")

        try:
            row = submit(target_id, task)["agent"]
        except (OSError, ValueError, TypeError, KeyError):
            return Startup(target_id, True, None, "unconfirmed")
        # Codex may report its conversation ID only after the first prompt.
        deadline = time.monotonic() + 5
        while True:
            if not verified(row):
                return Startup(target_id, True, None, "unconfirmed")
            if row.get("agent_status") in ("working", "done", "blocked") and conversation_id(row):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
            try:
                row = command("agent", "get", target_id)["agent"]
            except (OSError, ValueError, TypeError, KeyError):
                break
        return target_id, terminal_id
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(
            "Launch unconfirmed. Check the new Herdr pane for local prompts "
            "and list sessions before retrying."
        ) from exc


def discover() -> list[Live]:
    results = []
    try:
        snapshot = command("api", "snapshot")["snapshot"]
    except (KeyError, TypeError, ValueError):
        snapshot = command("agent", "list")
    workspaces = {w["workspace_id"]: w.get("label") for w in snapshot.get("workspaces", [])}
    tabs = {
        tab["tab_id"]: tab.get("label")
        for tab in snapshot.get("tabs", [])
        if tab.get("label") != str(tab.get("number"))
    }
    for row in snapshot["agents"]:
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
            workspaces.get(row["workspace_id"]) or row["workspace_id"],
            interactive(row),
            pane == os.environ.get("HERDR_PANE_ID"),
            workspace_id=row["workspace_id"],
            terminal_id=terminal_id,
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
                title=row.get("name")
                or tabs.get(row.get("tab_id"))
                or row.get("terminal_title_stripped")
                or row.get("terminal_title")
                or row.get("title")
                or pane,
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
        or not current.terminal
        or not session.terminal
        or current.terminal.terminal_id != session.terminal.terminal_id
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

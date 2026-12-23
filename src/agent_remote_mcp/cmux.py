"""Access existing cmux agents by verified UUID and terminal surface."""

import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

from .backend import (
    AGENTS,
    Agent,
    Live,
    State,
    Terminal,
    choice_visible,
    project_root,
    timestamp,
    uuid,
    visible_prompt,
)
from .local import cmux, cmux_path, rpc, run


class InboxUnavailable(ValueError):
    """The server cannot track a direct reply. Session reads may still work."""


def workspace_marker(workspace_id: object) -> Path | None:
    uid = uuid(workspace_id)
    return Path.home() / ".cache/agent-remote-mcp/cmux-workspaces" / uid if uid else None


def launch_root(session: Live, roots: dict[str, Path], native: Sequence[Live] = ()) -> Path | None:
    """Keep a verified launch anchored when the terminal enters a selected subproject."""
    terminal = session.terminal
    if not terminal or terminal.adapter != "cmux" or not session.pid:
        return None
    launch = terminal.launch_cwd
    if (
        not launch
        or roots.get(launch.name) != launch
        or launch not in session.cwd.parents
        or any(r.pid != session.pid or r.cwd != launch for r in native)
    ):
        return None
    current = project_root(roots, session.cwd)
    marker = workspace_marker(terminal.workspace_id)
    if not current or current == launch or not marker:
        return None
    # For pre-existing workspaces, verify the native process is still on this terminal.
    if marker.is_file() or (native and foreground_pid(terminal.tty, session.agent) == session.pid):
        return launch
    return None


def spawn(
    root: Path, agent: Agent, task: str, extra_args: tuple[str, ...], roots: dict[str, Path]
) -> Live | None:
    """Only fall back before submitting a workspace creation request."""
    try:
        if rpc("system.ping").get("pong") is not True:
            return None
    except (OSError, ValueError):
        return None

    prompt = [f"--prompt-interactive={task}"] if agent == "agy" else ["--", task]
    # Pass only trusted paths through the shell. The one-use file also prevents
    # a restored workspace from submitting the same task again.
    with tempfile.TemporaryDirectory() as directory:
        payload = Path(directory) / "launch.json"
        payload.write_text(json.dumps([str(root), [agent, *extra_args, *prompt]]))
        launcher = Path(__file__).with_name("_launch.py")
        command = shlex.join([sys.executable, "-I", str(launcher), str(payload)])
        try:
            workspace = rpc(
                "workspace.create",
                title=f"{root.name} · {agent}",
                cwd=str(root),
                initial_command=command,
                focus=False,
            )
        except (OSError, ValueError) as exc:
            raise ValueError("Launch unconfirmed. Check cmux before retrying.") from exc
        surface = workspace.get("surface_id")
        if not isinstance(surface, str) or not uuid(surface):
            raise ValueError("Missing launch surface. Check cmux before retrying.")
        marker = workspace_marker(workspace.get("workspace_id"))
        if marker:
            # Remember only the workspace ID. cmux supplies the per-session launch path.
            with suppress(OSError):
                marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                marker.touch(mode=0o600, exist_ok=False)

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                row = next((s for s in discover() if target(s) == surface), None)
                if row and input_state(row).get("agent"):
                    break
            except (OSError, ValueError, KeyError):
                # The terminal can be visible before its agent hooks register.
                pass
            time.sleep(0.4)
        else:
            raise ValueError(
                "Agent not registered. Check the new cmux workspace for local prompts "
                "and list sessions before retrying."
            )
    if row.agent != agent or (row.cwd != root and launch_root(row, roots) != root):
        raise ValueError("Unexpected agent or project. Check cmux before retrying.")
    return replace(row, cwd=root)


def external_inbox(*, create: bool) -> dict[str, str]:
    """Keep one private return address for callers outside cmux. Never use the focused tab."""
    path = Path.home() / ".cache/agent-remote-mcp/cmux-inbox"
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags |= os.O_RDWR | os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        if create:
            raise
        return {}
    with os.fdopen(fd, "r+" if create else "r") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise InboxUnavailable("Expected a private cmux inbox file owned by you.")
        fcntl.flock(fd, fcntl.LOCK_EX if create else fcntl.LOCK_SH)
        workspace, _, surface = file.read(128).strip().partition(" ")
        if uuid(workspace) and uuid(surface):
            if not create:
                return {"CMUX_WORKSPACE_ID": workspace, "CMUX_SURFACE_ID": surface}
            try:
                current = rpc("surface.input_state", surface_id=surface)
            except ValueError:
                current = {}
            if (
                current.get("terminal")
                and not current.get("agent")
                and current.get("surface_id") == surface
                and current.get("workspace_id") == workspace
            ):
                return {"CMUX_WORKSPACE_ID": workspace, "CMUX_SURFACE_ID": surface}
        if not create:
            return {}
        new = rpc(
            "workspace.create", title="Agent Remote MCP Inbox", cwd=str(Path.home()), focus=False
        )
        workspace, surface = new.get("workspace_id"), new.get("surface_id")
        if not workspace or not surface or not uuid(workspace) or not uuid(surface):
            raise InboxUnavailable("cmux did not provide a return address.")
        file.seek(0)
        file.write(f"{workspace} {surface}\n")
        file.truncate()
        return {"CMUX_WORKSPACE_ID": workspace, "CMUX_SURFACE_ID": surface}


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


def workspaces() -> list[dict]:
    tree = cmux("tree", "--all", "--json", "--id-format", "uuids")
    return [ws for window in tree["windows"] for ws in window["workspaces"]]


def foreground_pid(tty: str | None, agent: Agent) -> int | None:
    """Only accept the user's agent leading this terminal's foreground process group."""
    if not isinstance(tty, str) or not re.fullmatch(r"tty[\w.-]+|pts/\d+", tty):
        return None
    try:
        processes = run("ps", "-ww", "-t", tty, "-o", "pid=,pgid=,tpgid=,uid=,stat=,tty=,comm=")
    except ValueError:
        return None
    for line in processes.splitlines():
        fields = line.split(None, 6)
        if len(fields) != 7:
            continue
        pid, group, foreground, owner, status, device, executable = fields
        if (
            device == tty
            and pid == group == foreground
            and pid.isdecimal()
            and int(pid) > 0
            and owner == str(os.getuid())
            and status[0] not in "TZ"
            and Path(executable).name == agent
        ):
            return int(pid)
    return None


def resumed_agy_pid(row: dict, tty: str | None) -> int | None:
    """A restored agy can have a new PID before its first hook runs."""
    uid = uuid(row.get("session_id"))
    if not uid or not row.get("cwd") or not Path(row["cwd"]).is_absolute():
        return None
    pid = foreground_pid(tty, "agy")
    if not pid:
        return None
    try:
        args = run("ps", "-ww", "-p", str(pid), "-o", "args=").split()
        if args[1:3] != ["--conversation", uid] and args[1:2] != [f"--conversation={uid}"]:
            return None
        files = run("lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn")
        if f"n{Path(row['cwd']).resolve()}" in files.splitlines():
            return pid
    except (OSError, ValueError):
        pass
    return None


def active_rows() -> list[dict]:
    rows = cmux("sessions", "list", "--json", "--all")["sessions"]
    rows.sort(
        key=lambda s: (bool(s.get("active_for_surface")), s.get("started_at") or ""), reverse=True
    )
    tabs = {
        tab["id"]: (ws, tab)
        for ws in workspaces()
        for pane in ws["panes"]
        for tab in pane["surfaces"]
        if tab["type"] == "terminal"
    }
    found = {}
    for row in rows:
        surface = row.get("surface_id")
        if surface not in tabs or surface in found:
            continue
        ws, tab = tabs[surface]
        tty = tab.get("tty")
        if not row.get("stored_pid_exists"):
            if row.get("stored_pid_exists") is not False or AGENTS.get(row.get("agent")) != "agy":
                continue
            pid = resumed_agy_pid(row, tty)
            if not pid:
                continue
            row = {**row, "pid": pid}
        found[surface] = {
            **row,
            "tty": tty,
            "workspace_id": ws.get("id"),
            "workspace": ws.get("title"),
            "title": tab.get("title"),
        }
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
        launch = row.get("launch_working_directory")
        launch_cwd = None
        if (
            row.get("launch_backed") is True
            and row.get("active_for_surface") is True
            and isinstance(launch, str)
            and Path(launch).is_absolute()
        ):
            launch_cwd = Path(launch).resolve()
        terminal = Terminal(
            "cmux",
            surface,
            (row.get("workspace") or "")[:100],
            True,
            surface == os.environ.get("CMUX_SURFACE_ID"),
            launch_cwd,
            tty=row.get("tty"),
            recovered=row.get("stored_pid_exists") is False,
            workspace_id=uuid(row.get("workspace_id")),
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
    if session.terminal and session.terminal.recovered:
        # Until the hooks register the replacement process, never send keystrokes.
        return {**info, "agent": False}
    return info


def confirmed_agent(session: Live, info: dict) -> bool:
    # The cmux agent flag reports lifecycle tracking. Restored sessions may lack it.
    if info.get("agent"):
        return True
    return bool(
        info.get("agent") is False
        and session.terminal
        and session.pid
        and foreground_pid(session.terminal.tty, session.agent) == session.pid
    )


def waiting(session: Live, info: dict) -> bool:
    if (
        info.get("waiting_on_human")
        or info.get("lifecycle") == "needsInput"
        or info.get("state") in ("dialog", "menu", "choice", "selection")
    ):
        return True
    if (
        session.state in ("idle", "unknown")
        and info.get("lifecycle") != "running"
        and info.get("state") != "draft"
    ):
        with suppress(ValueError):
            return choice_visible(run("cmux", "read-screen", "--surface", target(session)))
    return False


def capabilities(session: Live, summary: dict) -> None:
    """A registered process can outlive the agent in the foreground."""
    try:
        info = input_state(session)
    except ValueError:
        info = {}
    if not confirmed_agent(session, info):
        summary["has_screen"] = False
        if not session.loaded:
            summary.update(can_send=False, can_interrupt=False)
        return
    if waiting(session, info):
        summary.update(state="needs_input", can_send=False, can_interrupt=False)
    elif not session.loaded and (
        not info.get("agent")
        or info.get("lifecycle") != "running"
        or info.get("blocks_typing")
        or (
            info.get("state") != "empty"
            and not (session.agent == "agy" and info.get("state") == "unknown")
        )
    ):
        summary["can_interrupt"] = False


def agy_prompt_empty(viewport: str) -> bool:
    last = visible_prompt("agy", viewport)
    return last is not None and (
        not last or bool(re.fullmatch(r"[\w-]+ mode: .*\(shift\+tab to cycle\)", last))
    )


def prompt_empty(session: Live, info: dict, viewport: str | None = None) -> bool:
    if session.agent == "agy" and info.get("state") == "unknown":
        if viewport is None:
            viewport = run("cmux", "read-screen", "--surface", target(session))
        return agy_prompt_empty(viewport)
    return info.get("state") == "empty"


def screen(session: Live) -> str:
    info = input_state(session)
    if not confirmed_agent(session, info):
        raise ValueError("cmux could not confirm this agent's screen.")
    viewport = run("cmux", "read-screen", "--surface", target(session))
    if not confirmed_agent(session, info):
        raise ValueError("The live terminal changed. Refresh list_sessions.")
    empty = prompt_empty(session, info, viewport)
    if not empty and not info.get("waiting_on_human") and info.get("lifecycle") != "needsInput":
        raise ValueError("There may be a draft in this terminal. Read replies without the screen.")
    return "\n".join(viewport.splitlines()[-24:])[-4000:]


def sync_name(surface: str, workspace: str, title: str) -> None:
    marker = workspace_marker(workspace)
    if marker is None:
        raise ValueError("Missing cmux workspace ID.")
    rpc("surface.action", action="rename", workspace_id=workspace, surface_id=surface, title=title)
    if not marker.is_file():
        return
    # Count all tabs, including browsers and terminals without a registered agent.
    for ws in workspaces():
        if ws["id"] == workspace:
            tabs = [tab["id"] for pane in ws["panes"] for tab in pane["surfaces"]]
            if tabs == [surface]:
                rpc("workspace.rename", workspace_id=workspace, title=title)
            return


def slash_command(session: Live, text: str) -> str | None:
    surface = target(session)

    def check_target(expected_pid: int | None) -> tuple[int, dict]:
        current = next((s for s in discover() if target(s) == surface), None)
        if (
            not current
            or current.id != session.id
            or not current.pid
            or (expected_pid and current.pid != expected_pid)
            or current.state != "idle"
            or not current.can_send
        ):
            raise ValueError("The live terminal changed. Refresh list_sessions.")
        info = input_state(session)
        if (
            not info.get("agent")
            or info.get("waiting_on_human")
            or info.get("lifecycle") not in ("idle", "backgroundWorkPending")
        ):
            raise ValueError("Slash commands require an idle agent without a pending prompt.")
        return current.pid, info

    pid, info = check_target(session.pid)
    if info.get("blocks_typing") or not prompt_empty(session, info):
        raise ValueError("Slash commands require an empty prompt.")

    # Paste keeps backslash escapes literal. Only press Enter on our own draft.
    run("cmux", "send", "--surface", surface, "--paste", "--", text)
    time.sleep(0.25)
    _, info = check_target(pid)
    draft = visible_prompt(session.agent, run("cmux", "read-screen", "--surface", surface))
    known_draft = info.get("state") == "draft" and info.get("draft_length", len(text)) == len(text)
    untracked = session.agent == "agy" and info.get("state") == "unknown"
    if draft != text or not (known_draft or untracked):
        raise ValueError("Command pasted but Enter withheld. Check the terminal before retrying.")
    run("cmux", "send-key", "--surface", surface, "enter")
    if text.startswith("/rename "):
        # Enter has already been sent. A title update must never replay the command.
        try:
            time.sleep(0.25)
            _, after = check_target(pid)
            if (
                after["workspace_id"] != info["workspace_id"]
                or after.get("blocks_typing")
                or not prompt_empty(session, after)
            ):
                raise ValueError("The terminal changed.")
            sync_name(surface, after["workspace_id"], text.removeprefix("/rename ").strip())
        except (ValueError, OSError, KeyError, TypeError):
            return "Check the session before retrying. Could not confirm cmux titles."
    return None


def message(session: Live, text: str) -> dict:
    if not text.strip() or "\0" in text:
        raise ValueError("A nonempty text message is required.")
    if target(session) == os.environ.get("CMUX_SURFACE_ID"):
        raise ValueError("Cannot message the session hosting this server.")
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
    info = input_state(session)
    if not confirmed_agent(session, info) or waiting(session, info):
        raise ValueError("cmux cannot confirm an agent ready for a message.")
    sender = None if os.environ.get("CMUX_SURFACE_ID") else external_inbox(create=True)
    # The helper can type a wake-up prompt. Untracked agents get inbox delivery only.
    if not info.get("agent") or not shutil.which("agent-msg", path=cmux_path()):
        raw = run(
            "cmux",
            "agent",
            "message",
            target(session),
            "--json",
            "--",
            "-",
            stdin=text,
            extra_env=sender,
        )
        receipt = json.loads(raw)
        if receipt.get("recipient_surface_id") != target(session) or not receipt.get("id"):
            raise ValueError("Delivery unconfirmed. Check the session before sending again.")
        return {
            "session_id": session.id,
            "message_id": receipt["id"][:8],
            "delivery": "Queued in cmux. The agent may read it on its next turn.",
        }
    result = run("agent-msg", address, "-", stdin=text, extra_env=sender).strip()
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
    if not session.terminal or session.terminal.adapter != "cmux":
        raise InboxUnavailable("This session has no cmux terminal.")
    sender = os.environ.get("CMUX_SURFACE_ID")
    if not sender:
        try:
            sender = external_inbox(create=False).get("CMUX_SURFACE_ID")
        except (OSError, ValueError) as exc:
            raise InboxUnavailable("Cannot read the cmux return address.") from exc
    if not sender:
        raise InboxUnavailable("No cmux return address for this message.")

    def inbox(surface: str) -> list[dict]:
        try:
            return cmux("agent", "inbox", "--json", "--surface", surface, "--limit", "100")[
                "messages"
            ]
        except (OSError, ValueError, KeyError) as exc:
            raise InboxUnavailable("Cannot read the cmux inbox.") from exc

    matches = [
        row
        for row in inbox(target(session))
        if row.get("recipient_surface_id") == target(session)
        and row["id"][:8].lower() == message_id.lower()
    ]
    if not matches:
        raise ValueError("No matching outgoing message in this terminal's recent inbox.")
    if len(matches) != 1:
        raise ValueError("Multiple outgoing messages have this ID prefix.")
    original = matches[0]
    if not original.get("sender_surface_id"):
        raise InboxUnavailable("This message has no cmux return address.")
    if original["sender_surface_id"] != sender:
        raise ValueError("No matching outgoing message in this terminal's recent inbox.")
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
    if not prompt_empty(session, info):
        raise ValueError("Interrupt requires an empty prompt.")
    run("cmux", "send-key", "--surface", target(session), "escape")
    return {"session_id": session.id, "interrupt_requested": True}

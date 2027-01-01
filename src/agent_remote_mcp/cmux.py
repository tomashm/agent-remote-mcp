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

from . import codex, composer, transcripts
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
    project_root,
    same_uuid,
    startup_prompt,
    timestamp,
    uuid,
    visible_prompt,
)
from .local import cmux, cmux_path, diagnostic, rpc, run


class InboxUnavailable(ValueError):
    """The server cannot track a direct reply. Session reads may still work."""


def workspace_marker(workspace_id: object) -> Path | None:
    uid = uuid(workspace_id)
    return Path.home() / ".cache/agent-remote-mcp/cmux-workspaces" / uid if uid else None


def surface_process(session: Live) -> bool:
    """Verify the PID on exactly one surface, including its workspace."""
    tab = session.terminal
    if not tab or not tab.workspace_id or not session.pid or tab.recovered:
        return False
    try:
        tree = cmux("top", "--all", "--json", "--id-format", "uuids")
        matches = [
            (workspace["id"], surface["id"])
            for window in tree["windows"]
            for workspace in window["workspaces"]
            for pane in workspace["panes"]
            for surface in pane["surfaces"]
            if session.pid in surface.get("top_level_pids", [])
            and session.pid in surface.get("cmux_process_pids", [])
        ]
        return (
            len(matches) == 1
            and same_uuid(matches[0][0], tab.workspace_id)
            and same_uuid(matches[0][1], tab.target)
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def anchored_session(session: Live, roots: dict[str, Path], native: Sequence[Live] = ()) -> Live:
    """Keep a verified launch anchored when the terminal changes directories."""
    terminal = session.terminal
    if not terminal or terminal.recovered or terminal.adapter != "cmux" or not session.pid:
        return session
    launch = terminal.launch_cwd
    if (
        not launch
        or launch == session.cwd
        or project_root(roots, launch) is None
        or any(r.pid != session.pid or r.cwd != launch for r in native)
    ):
        return session
    current = project_root(roots, session.cwd)
    marker = workspace_marker(terminal.workspace_id)
    if not marker or current == project_root(roots, launch):
        return session
    if not current or launch not in session.cwd.parents:
        if not native:
            return session
        if not surface_process(session):
            # Keep the independently registered session, without the unverified terminal.
            if len(native) == 1 and marker.is_file():
                diagnostic(
                    session, "discovery", "Launch confirmed but terminal process unavailable."
                )
                return native[0]
            return session
    # For pre-existing workspaces, verify the native process is still on this terminal.
    elif not marker.is_file() and not (native and foreground(session)):
        return session
    return replace(session, cwd=launch)


def spawn(
    root: Path,
    agent: Agent,
    task: str,
    extra_args: tuple[str, ...],
    roots: dict[str, Path],
    bind: BindTerminal | None = None,
    window_id: str | None = None,
) -> Live | Startup | None:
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
                cwd=str(root),
                initial_command=command,
                focus=False,
                **({"window_id": window_id} if window_id else {}),
            )
        except (OSError, ValueError) as exc:
            raise ValueError("Launch unconfirmed. Check cmux before retrying.") from exc
        surface = workspace.get("surface_id")
        if not isinstance(surface, str) or not uuid(surface):
            raise ValueError("Missing launch surface. Check cmux before retrying.")
        if bind and (workspace_id := uuid(workspace.get("workspace_id"))):
            bind(surface, workspace_id)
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
                if row and confirmed_agent(row, input_state(row)):
                    break
            except (OSError, ValueError, KeyError):
                # The terminal can be visible before its agent hooks register.
                pass
            time.sleep(0.4)
        else:
            # A startup prompt may appear before the first session hook.
            return startup(workspace, agent, not payload.exists())
    if row.agent != agent or anchored_session(row, roots).cwd != root:
        raise ValueError("Unexpected agent or project. Check cmux before retrying.")
    return replace(row, cwd=root)


def startup(workspace: dict, agent: Agent, launched: bool) -> Startup:
    surface = workspace["surface_id"]
    name = workspace.get("workspace_id") or surface
    reason = None
    started = False
    with suppress(OSError, ValueError, KeyError, TypeError):
        info = rpc("surface.input_state", surface_id=surface)
        if (
            info.get("terminal")
            and info.get("surface_id") == surface
            and workspace.get("workspace_id")
            and same_uuid(info.get("workspace_id"), workspace["workspace_id"])
        ):
            started = launched and bool(info.get("agent"))
            if dialog(info):
                reason = "local input"
            if launched and not started:
                started = any(
                    foreground_pid(tab.get("tty"), agent) is not None
                    for ws in workspaces()
                    if same_uuid(ws["id"], workspace["workspace_id"])
                    for pane in ws["panes"]
                    for tab in pane["surfaces"]
                    if tab["id"] == surface
                )
            viewport = run("cmux", "read-screen", "--surface", surface)
            reason = startup_prompt(viewport) or reason
    return Startup(name, started, reason, "unconfirmed" if launched else "not_submitted")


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
                and same_uuid(current.get("workspace_id"), workspace)
            ):
                return {"CMUX_WORKSPACE_ID": workspace, "CMUX_SURFACE_ID": surface}
        if not create:
            return {}
        new = rpc("workspace.create", cwd=str(Path.home()), focus=False)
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


def launched_codex(tabs: dict[str, tuple[dict, dict]]) -> dict[str, Live]:
    """Initial commands may lack both a shell tty report and a cmux session record."""
    marked = {
        uuid(surface): ws["id"]
        for surface, (ws, tab) in tabs.items()
        if not tab.get("tty") and (marker := workspace_marker(ws.get("id"))) and marker.is_file()
    }
    if not marked:
        return {}
    candidates = {}
    tree = cmux("top", "--all", "--json", "--id-format", "uuids")
    for window in tree["windows"]:
        for ws in window["workspaces"]:
            for pane in ws["panes"]:
                for tab in pane["surfaces"]:
                    surface = uuid(tab["id"])
                    if not surface or not same_uuid(ws["id"], marked.get(surface)):
                        continue
                    pids = set(tab.get("top_level_pids", [])) & set(
                        tab.get("cmux_process_pids", [])
                    )
                    for pid in pids:
                        if type(pid) is int and pid > 0:
                            candidates.setdefault(surface, set()).add(pid)
    threads = codex.open_threads({pid for group in candidates.values() for pid in group})
    result = {}
    for surface, group in candidates.items():
        matches = group.intersection(threads)
        if len(matches) == 1:
            pid = matches.pop()
            if sum(pid in pids for pids in candidates.values()) == 1:
                result[surface] = threads[pid]
    return result


def active_rows() -> list[dict]:
    rows = cmux("sessions", "list", "--json", "--all")["sessions"]
    rows.sort(
        key=lambda s: (bool(s.get("active_for_surface")), s.get("started_at") or ""), reverse=True
    )
    tabs = {
        uuid(tab["id"]) or tab["id"]: (ws, tab)
        for ws in workspaces()
        for pane in ws["panes"]
        for tab in pane["surfaces"]
        if tab["type"] == "terminal"
    }
    found = {}
    for row in rows:
        surface = uuid(row.get("surface_id")) or row.get("surface_id")
        if surface not in tabs or surface in found:
            continue
        ws, tab = tabs[surface]
        tty = tab.get("tty")
        if (
            not tty
            and row.get("agent") == "codex"
            and row.get("active_for_surface") is False
            and (marker := workspace_marker(ws.get("id")))
            and marker.is_file()
        ):
            # A helper can be the only registry entry for a shell-less launch.
            continue
        if not row.get("stored_pid_exists"):
            if row.get("stored_pid_exists") is not False or AGENTS.get(row.get("agent")) != "agy":
                continue
            pid = resumed_agy_pid(row, tty)
            if not pid:
                continue
            row = {**row, "pid": pid}
        found[surface] = {
            **row,
            "surface_id": tab["id"],
            "tty": tty,
            "workspace_id": ws.get("id"),
            "workspace": ws.get("title"),
            "title": tab.get("title"),
        }
    with suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
        for surface, thread in launched_codex(tabs).items():
            ws, tab = tabs[surface]
            found[surface] = {
                "thread": thread,
                "surface_id": tab["id"],
                "workspace_id": ws["id"],
                "workspace": ws.get("title"),
                "title": tab.get("title"),
            }
    return list(found.values())


def discover() -> list[Live]:
    results = []
    for row in active_rows():
        surface = row["surface_id"]
        if isinstance(thread := row.get("thread"), Live):
            terminal = Terminal(
                "cmux",
                surface,
                (row["workspace"] or "")[:100],
                True,
                same_uuid(surface, os.environ.get("CMUX_SURFACE_ID")),
                workspace_id=uuid(row["workspace_id"]),
            )
            session = replace(thread, terminal=terminal, title=row["title"] or thread.title)
            if foreground(session):
                results.append(session)
            continue
        agent = AGENTS.get(row.get("agent"))
        uid = uuid(row.get("session_id"))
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


def foreground(session: Live) -> bool:
    terminal = session.terminal
    if not terminal or not session.pid or terminal.recovered:
        return False
    if terminal.tty or session.agent not in ("codex", "claude") or not terminal.workspace_id:
        return foreground_pid(terminal.tty, session.agent) == session.pid
    if session.agent == "claude" and not surface_process(session):
        return False
    # A workspace initial command can sit under login without cmux shell integration.
    # Only trust the exact registered process in the foreground group of its own tty.
    try:
        row = run(
            "ps",
            "-ww",
            "-p",
            str(session.pid),
            "-o",
            "pid=,ppid=,pgid=,tpgid=,uid=,stat=,tty=,comm=",
        )
        pid, parent, group, active, owner, status, tty, command = row.strip().split(None, 7)
        return bool(
            pid == str(session.pid)
            and group == active
            and group in (pid, parent)
            and owner == str(os.getuid())
            and status[0] not in "TZ"
            and re.fullmatch(r"tty[\w.-]+|pts/\d+", tty)
            and Path(command).name == session.agent
            and (group == pid or run("ps", "-p", parent, "-o", "comm=").strip() == "/usr/bin/login")
        )
    except (ValueError, OSError):
        return False


def input_state(session: Live) -> dict:
    info = rpc("surface.input_state", surface_id=target(session))
    if not info.get("terminal") or info.get("surface_id") != target(session):
        raise ValueError("The live terminal changed. Refresh list_sessions.")
    if session.terminal and session.terminal.recovered:
        # Until the hooks register the replacement process, never send keystrokes.
        return {**info, "agent": False}
    if (
        session.agent == "codex"
        and session.terminal
        and (session.terminal.tty or session.terminal.workspace_id)
        and info.get("state") in ("draft", "unknown")
        and confirmed_agent(session, info)
        and not dialog(info)
        and info.get("workspace_id")
        and composer.read(target(session), info["workspace_id"]) == ""
    ):
        return {**info, "state": "empty", "_placeholder": True, "blocks_typing": False}
    return info


def confirmed_agent(session: Live, info: dict) -> bool:
    # The cmux agent flag reports lifecycle tracking. Restored sessions may lack it.
    if info.get("agent"):
        return True
    if session.codex_started is not None:
        return bool(
            session.terminal
            and same_uuid(session.terminal.workspace_id, info.get("workspace_id"))
            and foreground(session)
        )
    return bool(
        info.get("agent") is False
        and session.terminal
        and session.pid
        and foreground_pid(session.terminal.tty, session.agent) == session.pid
    )


def dialog(info: dict) -> bool:
    return bool(
        info.get("waiting_on_human")
        or info.get("lifecycle") == "needsInput"
        or info.get("state") in ("dialog", "menu", "choice", "selection")
    )


def waiting(session: Live, info: dict) -> bool:
    if dialog(info):
        return True
    if (
        (
            session.state in ("idle", "unknown")
            or (
                session.agent == "agy"
                and session.state == "working"
                and info.get("state") == "unknown"
            )
        )
        and info.get("lifecycle") != "running"
        and info.get("state") != "draft"
    ):
        with suppress(ValueError):
            return choice_visible(run("cmux", "read-screen", "--surface", target(session)))
    return False


def claude_composer(view: str) -> tuple[str, int] | None:
    """A plain one-line composer sits between two rules below the conversation."""
    lines = view.rstrip().splitlines()
    for i in range(len(lines) - 2, 0, -1):
        if lines[i].lstrip().startswith("❯"):
            border = lines[i - 1].strip()
            if (
                border.startswith("──")
                and lines[i + 1].strip().startswith("──")
                and not choice_visible(view)
                and not re.search(
                    r"(?i)esc to (cancel|decline)|enter to (confirm|select)", " ".join(lines[i:])
                )
            ):
                return lines[i].lstrip()[1:].strip(), len(border)
            return None
    return None


def claude_field(session: Live, info: dict, view: str) -> str | None:
    tab = session.terminal
    if (
        not tab
        or not tab.workspace_id
        or not same_uuid(tab.workspace_id, info.get("workspace_id"))
        or dialog(info)
        or not claude_composer(view)
    ):
        return None
    row = next(line for line in reversed(view.splitlines()) if line.lstrip().startswith("❯"))
    return composer.claude_input(tab.target, info["workspace_id"], row)


def finished_claude(session: Live, info: dict) -> bool:
    """A stale lifecycle can survive Stop. Never restore controls on that evidence."""
    if (
        session.agent != "claude"
        or info.get("lifecycle") != "needsInput"
        or info.get("state") not in ("draft", "empty")
    ):
        return False
    last = next(transcripts.claude_events(session.uid), None)
    if not last or last["type"] != "assistant" or last["message"].get("stop_reason") != "end_turn":
        return False
    with suppress(OSError, ValueError):
        return claude_composer(run("cmux", "read-screen", "--surface", target(session))) is not None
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
        summary.update(
            state="idle" if finished_claude(session, info) else "needs_input",
            can_send=False,
            can_interrupt=False,
        )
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


def codex_view(viewport: str) -> str:
    if any(
        "Command Center" in line.partition("│")[0] and "│" in line
        for line in viewport.splitlines()[-4:]
    ):
        return "\n".join(line.partition("│")[2] for line in viewport.splitlines())
    return viewport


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
    if session.agent == "codex":
        viewport = codex_view(viewport)
    elif session.agent == "claude" and not dialog(info) and visible_prompt("claude", viewport):
        if info.get("blocks_typing") or claude_field(session, info, viewport) != "":
            diagnostic(session, "screen", "Cannot distinguish a Claude draft from a suggestion.")
            raise ValueError(
                "There may be a draft in this terminal. Read replies without the screen."
            )
        # Omit the suggestion so plain-text readers see the same empty field.
        lines = viewport.splitlines()
        for index in reversed(range(len(lines))):
            if lines[index].lstrip().startswith("❯"):
                lines[index] = "❯ "
                break
        viewport = "\n".join(lines)
    return "\n".join(viewport.splitlines()[-24:])[-4000:]


def rendered_screen(session: Live) -> str:
    """Inspect the visible cells of this verified surface, excluding scrollback."""
    info = input_state(session)
    terminal = session.terminal
    workspace = info.get("workspace_id")
    if (
        not terminal
        or not same_uuid(terminal.workspace_id, workspace)
        or not isinstance(workspace, str)
        or not confirmed_agent(session, info)
        or (not dialog(info) and (info.get("blocks_typing") or info.get("state") != "empty"))
    ):
        return ""
    grid = composer.frame(target(session), workspace)
    if not grid or not grid.get("full") or grid.get("anchor") != "screen":
        return ""
    lines = [""] * min(24, grid["rows"])
    for span in grid["row_spans"]:
        y = span["row"] - grid["rows"]
        if -len(lines) <= y < 0:
            lines[y] += span["text"]
    if not confirmed_agent(session, input_state(session)):
        return ""
    return "\n".join(line.rstrip() for line in lines)[-4000:]


def idle_prompt(session: Live, view: str) -> bool:
    """An empty composer is a status hint. Wake-ups still require live identity checks."""
    try:
        info = input_state(session)
        if (
            not confirmed_agent(session, info)
            or dialog(info)
            or info.get("blocks_typing")
            or info.get("lifecycle") == "running"
            or not prompt_empty(session, info, view)
        ):
            return False
        if session.agent == "codex":
            return bool(
                info.get("workspace_id")
                and composer.read(target(session), info["workspace_id"]) == ""
            )
        return (
            agy_prompt_empty(view)
            if session.agent == "agy"
            else visible_prompt(session.agent, view) == ""
        )
    except (ValueError, OSError, KeyError, TypeError):
        return False


def sync_name(surface: str, workspace: str, title: str) -> None:
    marker = workspace_marker(workspace)
    if marker is None:
        raise ValueError("Missing cmux workspace ID.")
    rpc("surface.action", action="rename", workspace_id=workspace, surface_id=surface, title=title)
    if not marker.is_file():
        return
    # Count all tabs, including browsers and terminals without a registered agent.
    for ws in workspaces():
        if same_uuid(ws["id"], workspace):
            tabs = [tab["id"] for pane in ws["panes"] for tab in pane["surfaces"]]
            if tabs == [surface]:
                rpc("workspace.rename", workspace_id=workspace, title=title)
            return


NUDGE = "Check your cmux inbox."


def verified_composer(session: Live, info: dict) -> bool:
    """A missing lifecycle hook permits only an inbox nudge on a verified Codex grid."""
    terminal = session.terminal
    if not (
        session.agent == "codex"
        and session.state == "unknown"
        and terminal
        and same_uuid(terminal.workspace_id, info.get("workspace_id"))
        and not terminal.own
        and not terminal.recovered
        and foreground(session)
        and info.get("lifecycle") != "running"
        and not dialog(info)
    ):
        return False
    view = codex_view(run("cmux", "read-screen", "--surface", target(session)))
    return bool(
        view.strip()
        and not choice_visible(view)
        and not re.search(r"(?i)esc (?:to )?interrupt", view)
        and visible_prompt("codex", view) is not None
    )


def submit_codex(session: Live, info: dict, text: str, message_id: str | None = None) -> bool:
    """Paste once. Never submit or erase text that cannot be attributed to this operation."""
    surface = target(session)
    workspace = info.get("workspace_id")
    terminal = session.terminal
    fallback = message_id is not None and text == NUDGE and session.state == "unknown"
    if (
        not terminal
        or not (terminal.tty or terminal.workspace_id)
        or not isinstance(workspace, str)
        or not uuid(workspace)
        or not session.pid
        or (terminal.workspace_id and not same_uuid(terminal.workspace_id, workspace))
        or (not info.get("agent") and not fallback)
        or dialog(info)
        or info.get("state") != "empty"
        or info.get("blocks_typing")
        or terminal.own
        or terminal.recovered
    ):
        raise ValueError("Cannot verify an empty Codex prompt.")

    def matches(value: str, *, cleanup: bool = False) -> bool:
        active = next((s for s in discover() if target(s) == surface), None)
        if (
            not active
            or not active.can_send
            or (
                active.state != "idle"
                and not (cleanup and active.state == "working")
                and not (fallback and active.state == "unknown")
            )
            or not active.terminal
            or active.terminal.recovered
            or (
                active.terminal.workspace_id
                and not same_uuid(active.terminal.workspace_id, workspace)
            )
            or (active.id, active.pid, active.cwd) != (session.id, session.pid, session.cwd)
        ):
            return False
        current = rpc("surface.input_state", surface_id=surface)
        if fallback and not cleanup and not verified_composer(active, current):
            return False
        return bool(
            current.get("terminal")
            and current.get("surface_id") == surface
            and same_uuid(current.get("workspace_id"), workspace)
            and (confirmed_agent(active, current) if fallback else current.get("agent"))
            and not dialog(current)
            and foreground(session)
            and composer.read(surface, workspace) == value
        )

    def queued() -> bool:
        return message_id is None or outgoing(session, message_id)["state"] == "queued"

    if not queued():
        return False
    if not matches(""):
        raise ValueError("Cannot verify an empty Codex prompt.")
    # Only override cmux's draft classification for a freshly verified faint placeholder.
    override = ("--force",) if info.get("_placeholder") else ()
    run("cmux", "send", "--surface", surface, "--paste", *override, "--", text)
    try:
        time.sleep(0.35)
        if not queued():
            return False
        if not matches(text):
            raise ValueError("Could not verify the pasted text. Enter withheld.")
        if not queued():
            return False
        run("cmux", "send-key", "--surface", surface, "enter")
        time.sleep(0.35)
    finally:
        # The inbox hook can collect the message between paste and Enter. An Enter
        # can also be swallowed by the TUI. Only clean up our own intact single line.
        if matches(text, cleanup=True):
            run("cmux", "send-key", "--surface", surface, "ctrl+u")
            time.sleep(0.15)
            if not matches("", cleanup=True):
                raise ValueError("Could not confirm prompt cleanup. Check the terminal.")
            if message_id is None or queued():
                raise ValueError("Unsubmitted text was cleared. Check the session.")
    return True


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
    if (
        session.agent == "codex"
        and session.terminal
        and (session.terminal.tty or session.terminal.workspace_id)
    ):
        submit_codex(session, info, text)
    else:
        run("cmux", "send", "--surface", surface, "--paste", "--", text)
        time.sleep(0.25)
        _, info = check_target(pid)
        draft = visible_prompt(session.agent, run("cmux", "read-screen", "--surface", surface))
        known_draft = info.get("state") == "draft" and info.get("draft_length", len(text)) == len(
            text
        )
        untracked = session.agent == "agy" and info.get("state") == "unknown"
        if draft != text or not (known_draft or untracked):
            raise ValueError(
                "Command pasted but Enter withheld. Check the terminal before retrying."
            )
        run("cmux", "send-key", "--surface", surface, "enter")
    if text.startswith("/rename "):
        # Enter has already been sent. A title update must never replay the command.
        try:
            time.sleep(0.25)
            _, after = check_target(pid)
            if (
                not same_uuid(after["workspace_id"], info["workspace_id"])
                or after.get("blocks_typing")
                or not prompt_empty(session, after)
            ):
                raise ValueError("The terminal changed.")
            sync_name(surface, after["workspace_id"], text.removeprefix("/rename ").strip())
        except (ValueError, OSError, KeyError, TypeError):
            return "Check the session before retrying. Could not confirm cmux titles."
    return None


def inbox(surface: str) -> list[dict]:
    try:
        return cmux("agent", "inbox", "--json", "--surface", surface, "--limit", "100")["messages"]
    except (OSError, ValueError, KeyError) as exc:
        raise InboxUnavailable("Cannot read the cmux inbox.") from exc


def outgoing(session: Live, message_id: str) -> dict:
    """Match the recipient, original ID and local return address before trusting any state."""
    surface = target(session)
    sender = os.environ.get("CMUX_SURFACE_ID")
    if not sender:
        try:
            sender = external_inbox(create=False).get("CMUX_SURFACE_ID")
        except (OSError, ValueError) as exc:
            raise InboxUnavailable("Cannot read the cmux return address.") from exc
    if not sender:
        raise InboxUnavailable("No cmux return address for this message.")
    matches = [
        row
        for row in inbox(surface)
        if row.get("recipient_surface_id") == surface
        and row["id"].lower().startswith(message_id.lower())
    ]
    if len(matches) > 1:
        raise ValueError("Multiple outgoing messages have this ID prefix.")
    if matches and not matches[0].get("sender_surface_id"):
        raise InboxUnavailable("This message has no cmux return address.")
    if not matches or matches[0]["sender_surface_id"] != sender:
        raise ValueError("No matching outgoing message in this terminal's recent inbox.")
    return matches[0]


def wake_blocker(session: Live) -> str | None:
    """Explain a queued receipt without exposing the screen or the draft."""
    if session.state == "working":
        return "The agent is working. Waiting for its next inbox check."
    if session.state == "needs_input":
        return "The agent needs input before it can collect the message."
    if not session.pid or not session.can_send:
        return "Cannot verify an idle agent."
    try:
        info = input_state(session)
        if session.state == "unknown":
            if (
                not verified_composer(session, info)
                or composer.read(target(session), info["workspace_id"]) != ""
            ):
                return "Cannot verify the idle prompt."
        elif not info.get("agent") or not foreground(session):
            return "Cannot verify the foreground agent."
        if info.get("lifecycle") == "running":
            return "The terminal reports work in progress."
        if dialog(info) or waiting(session, info):
            return "A terminal selection needs attention."
        if info.get("blocks_typing") or not prompt_empty(session, info):
            return "A draft or blocked prompt prevents a safe wake-up."
    except (OSError, ValueError, KeyError, TypeError):
        return "Cannot verify the terminal input."
    return None


class WakeBlocked(ValueError):
    """A fixed explanation that is safe to log and return to the client."""


def wake(session: Live, message_id: str, *, idle_only: bool = False) -> str:
    """Submit a wake-up only on the same idle agent. Never paste the message twice."""
    surface = target(session)
    nudge = NUDGE

    def check() -> dict:
        current = next((s for s in discover() if target(s) == surface), None)
        if (
            not current
            or current.id != session.id
            or not current.terminal
            or not session.terminal
            or (
                session.terminal.workspace_id
                and not same_uuid(current.terminal.workspace_id, session.terminal.workspace_id)
            )
            or (
                current.cwd != session.cwd
                and not (current.terminal.launch_cwd == session.terminal.launch_cwd == session.cwd)
            )
            or current.pid != session.pid
            or not current.pid
            or current.state not in ("idle", "unknown")
            or not current.can_send
        ):
            raise WakeBlocked("Cannot verify the idle agent on the original surface.")
        if not foreground(current):
            raise WakeBlocked("Cannot verify the foreground agent.")
        info = input_state(current)
        if current.state == "unknown":
            if session.state != "unknown" or not verified_composer(current, info):
                raise WakeBlocked("Cannot verify the idle prompt.")
        elif (
            not info.get("agent")
            or dialog(info)
            or ((idle_only or session.agent == "claude") and info.get("lifecycle") == "running")
        ):
            raise WakeBlocked("The terminal is blocked.")
        return info

    info = check()
    if info.get("blocks_typing") or not prompt_empty(session, info):
        return "A draft or blocked prompt prevents a safe wake-up."
    before = run("cmux", "read-screen", "--surface", surface)
    if choice_visible(before):
        return "A terminal selection needs attention."
    if (
        session.agent == "codex"
        and session.terminal
        and (session.terminal.tty or session.terminal.workspace_id)
    ):
        submitted = submit_codex(session, info, nudge, message_id)
        return "Wake-up sent. Pickup is still pending." if submitted else ""
    if outgoing(session, message_id)["state"] != "queued":
        return ""
    if session.agent == "claude":
        if claude_field(session, info, before) != "":
            return "Cannot verify an empty Claude prompt."

        def intact() -> bool:
            current = check()
            if current.get("state") != "draft" or current.get("draft_length", len(nudge)) != len(
                nudge
            ):
                return False
            view = run("cmux", "read-screen", "--surface", surface)
            return claude_field(session, current, view) == nudge

        run("cmux", "send", "--surface", surface, "--paste", "--", nudge)
        time.sleep(0.35)
        queued = outgoing(session, message_id)["state"] == "queued"
        if not intact():
            return "The wake-up text was incomplete or edited. Enter was withheld."
        if queued:
            run("cmux", "send-key", "--surface", surface, "enter")
            time.sleep(0.35)
            # Once work starts the field belongs to the agent again.
            try:
                if not intact():
                    return "Wake-up sent. Pickup is still pending."
            except WakeBlocked:
                return "Wake-up sent. Pickup is still pending."
        # The listener collected the message during paste, or Enter had no effect.
        # Clear only our exact, unedited line with its cursor still at the end.
        run("cmux", "send-key", "--surface", surface, "ctrl+u")
        time.sleep(0.15)
        if claude_field(session, check(), run("cmux", "read-screen", "--surface", surface)) != "":
            raise WakeBlocked("Could not confirm prompt cleanup. Check the terminal.")
        return "Unsubmitted wake-up cleared. Check the terminal." if queued else ""

    run("cmux", "send", "--surface", surface, "--paste", "--", nudge)
    time.sleep(0.35)
    info = check()
    viewport = run("cmux", "read-screen", "--surface", surface)
    draft = info.get("state") == "draft" and info.get("draft_length", len(nudge)) == len(nudge)
    untracked = session.agent == "agy" and info.get("state") == "unknown"
    # Some integrations report only the first line of a multiline draft.
    after = viewport.rpartition(nudge)[2].splitlines()
    if (
        not (draft or untracked)
        or visible_prompt(session.agent, viewport) != nudge
        or (len(after) > 1 and after[1].strip() and not after[1].strip().startswith("─"))
        or choice_visible(viewport)
    ):
        return "The wake-up text was incomplete or edited. Enter was withheld."
    if outgoing(session, message_id)["state"] != "queued":
        return ""
    run("cmux", "send-key", "--surface", surface, "enter")
    return "Wake-up sent. Pickup is still pending."


def confirm(session: Live, message_id: str, *, idle_only: bool = False) -> dict:
    receipt = {"session_id": session.id, "message_id": message_id[:8]}
    reason = "The agent has not picked up the message."
    for attempt in range(8):
        try:
            state = outgoing(session, message_id)["state"]
        except (OSError, ValueError, KeyError, TypeError):
            state = "unknown"
        if state in ("read", "delivered"):
            return {**receipt, "delivery": state}
        if state == "failed":
            diagnostic(session, "delivery", "The terminal reported failed delivery.")
            return {
                **receipt,
                "delivery": "failed",
                "delivery_note": "Not delivered. cmux reported failure.",
            }
        if state != "queued":
            diagnostic(session, "delivery", "Cannot verify the inbox receipt.")
            return {
                **receipt,
                "delivery": "unknown",
                "delivery_note": "Delivery unconfirmed. Check the inbox before retrying.",
            }
        if attempt == 2 and session.pid:
            try:
                reason = wake(session, message_id, idle_only=idle_only) or reason
            except WakeBlocked as exc:
                reason = str(exc)
            except (OSError, ValueError, KeyError, TypeError):
                reason = (
                    "The agent is working. Waiting for its next inbox check."
                    if session.state == "working"
                    else "Could not confirm a safe wake-up on this terminal."
                )
        if attempt < 7:
            time.sleep(0.25)
    diagnostic(session, "wake", reason)
    return {
        **receipt,
        "delivery": "queued",
        "delivery_note": f"Not delivered yet. {reason} Check this message ID before resending.",
    }


def message(session: Live, text: str, *, idle_only: bool = False) -> dict:
    if not text.strip() or "\0" in text:
        raise ValueError("A nonempty text message is required.")
    surface = target(session)
    if surface == os.environ.get("CMUX_SURFACE_ID"):
        raise ValueError("Cannot message the session hosting this server.")
    if session.pid:
        current = next((r for r in discover() if target(r) == surface), None)
        if current is None or current.id != session.id or current.pid != session.pid:
            raise ValueError("Not delivered. The live terminal changed. Refresh list_sessions.")
        if idle_only and current.state != "idle":
            raise NotIdle("The agent is no longer idle.")
    info = input_state(session)
    if idle_only and (
        info.get("lifecycle") == "running"
        or info.get("blocks_typing")
        or waiting(session, info)
        or not prompt_empty(session, info)
    ):
        raise NotIdle("Cannot verify an empty idle prompt.")
    if not confirmed_agent(session, info) or waiting(session, info):
        raise ValueError(
            "Not delivered. cmux cannot confirm an agent ready for a message. "
            "Refresh list_sessions and check read_session with include_screen=true."
        )
    sender = None if os.environ.get("CMUX_SURFACE_ID") else external_inbox(create=True)
    # Let Claude's hooks wake it. For CLIs that need typing, control the wake-up here
    # so we can recheck the complete draft before committing any input.
    try:
        if (
            session.agent == "claude"
            and info.get("agent")
            and shutil.which("agent-msg", path=cmux_path())
        ):
            result = run("agent-msg", surface, "-", stdin=text, extra_env=sender).strip()
            match = re.fullmatch(r"sent ([a-fA-F0-9]{8}) to (.+?): (.+)", result)
            if not match:
                raise ValueError
            message_id = match[1]
        else:
            raw = run(
                "cmux",
                "agent",
                "message",
                surface,
                "--json",
                "--",
                "-",
                stdin=text,
                extra_env=sender,
            )
            receipt = json.loads(raw)
            if receipt.get("recipient_surface_id") != surface or not uuid(receipt.get("id")):
                raise ValueError
            message_id = receipt["id"]
    except (ValueError, OSError, AttributeError) as exc:
        raise DeliveryUnconfirmed(
            "Delivery unconfirmed. Check the session before sending again."
        ) from exc
    return {**confirm(session, message_id, idle_only=idle_only), "_original": message_id}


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
    original = outgoing(session, message_id)
    sender = original["sender_surface_id"]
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

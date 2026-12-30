"""Optional, passive lifecycle observations for standalone Codex and agy terminals."""

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Literal

from .backend import Live, State, timestamp, uuid

type Provider = Literal["agy", "codex", "claude"]
STATES: dict[str, State] = {
    "SessionStart": "idle",
    "UserPromptSubmit": "working",
    "PreInvocation": "working",
    "PermissionRequest": "needs_input",
    "Stop": "idle",
    "Interrupt": "interrupted",
}
MAX_AGE = 86400


def directory() -> Path:
    return Path.home() / ".cache/agent-remote-mcp"


def record(agent: Provider, data: dict) -> None:
    """Persist identifiers and paths only. Never copy the raw event or return instructions."""
    if agent == "agy":
        uid = uuid(data.get("conversationId"))
        if data.get("rootConversationId") and data["rootConversationId"] != uid:
            return
        event = data.get("hookEventName")
        workspaces = data.get("workspacePaths") or []
        cwd = workspaces[0] if len(workspaces) == 1 else None
        transcript = data.get("transcriptPath")
    else:
        uid = uuid(data.get("session_id"))
        event = data.get("hook_event_name")
        cwd = data.get("cwd")
        transcript = data.get("transcript_path")
    if not uid:
        return
    if cwd and (os.getenv("AGENT_REMOTE_SESSION_ID") or os.getenv("HERDR_PANE_ID")):
        from .missions import observe_hook

        observe_hook(f"{agent}/{uid}", Path(cwd), STATES.get(event, "unknown"))
    if os.getenv("AGENT_REMOTE_MANAGED") or data.get("agent_id"):
        return
    dest = directory() / f"{agent}-{uid}.json"
    from .signals import CLOSE, action

    marker = dest.with_suffix(".permission")
    if event == "PermissionRequest" or (event in CLOSE and marker.exists()):
        if event == "PermissionRequest" and cwd and Path(cwd).is_absolute():
            signal = {"cwd": cwd, "tool": action(data.get("tool_name") or data.get("toolName"))}
        elif marker.is_file() and not marker.is_symlink():
            signal = {"cwd": json.loads(marker.read_bytes())["cwd"]}
        else:
            return
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent, mode="w", delete=False) as f:
            json.dump({**signal, "event": event}, f)
        os.replace(f.name, marker)
    if event == "SessionEnd":
        dest.unlink(missing_ok=True)
        return
    if event not in STATES or not cwd or not Path(cwd).is_absolute() or agent == "claude":
        return
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, mode="w", delete=False) as file:
        json.dump({"cwd": cwd, "event": event, "transcript": transcript}, file)
    os.replace(file.name, dest)


def discover() -> list[Live]:
    results = []
    for path in directory().glob("*.json"):
        agent, _, token = path.stem.partition("-")
        uid = uuid(token)
        if agent not in ("codex", "agy") or not uid or path.is_symlink():
            continue
        try:
            info = path.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 16384:
                continue
            if time.time() - info.st_mtime > MAX_AGE:
                continue
            data = json.loads(path.read_bytes())
            cwd = Path(data["cwd"])
            if not cwd.is_absolute():
                continue
            results.append(
                Live(
                    agent,
                    uid,
                    cwd.resolve(),
                    f"{agent} (last hook)",
                    STATES[data["event"]],
                    timestamp(info.st_mtime),
                    Path(data["transcript"]) if data.get("transcript") else None,
                )
            )
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return results

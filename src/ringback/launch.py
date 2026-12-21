"""Launch interactive agents in background cmux workspaces."""

import shlex
import tempfile
from pathlib import Path
from secrets import token_hex

from .local import rpc
from .sessions import Agent

COMMANDS: dict[Agent, str] = {
    "claude": "claude",
    "codex": "codex",
    "agy": "agy --prompt-interactive",
}


def spawn(root: Path, agent: Agent, task: str) -> dict:
    if not task.strip() or "\0" in task:
        raise ValueError("A nonempty task is required.")
    command = COMMANDS[agent]
    name = f"Ringback {agent} {token_hex(3)}"
    # Only a generated path enters the terminal or shell history. Read the task
    # as one argument, then remove the private file before starting the CLI.
    with tempfile.NamedTemporaryFile(mode="w", prefix="ringback-", delete=False) as file:
        file.write(
            "Task delegated through Ringback. Report the result in this session. "
            "Keep the normal approval rules for this project.\n\n" + task
        )
    path = shlex.quote(file.name)
    launch = (
        f"ringback_task=$(/bin/cat {path}) && /bin/unlink {path} && "
        f'{command} "$ringback_task"; unset ringback_task\r'
    )
    try:
        result = rpc(
            "workspace.create",
            title=name,
            cwd=str(root),
            focus=False,
            initial_input=launch,
        )
    except Exception:
        Path(file.name).unlink(missing_ok=True)
        raise
    return {
        "workspace": name,
        "project": root.name,
        "agent": agent,
        "launch_id": result["surface_id"],
        "state": "starting",
    }

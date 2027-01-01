"""Run local tools. Never forward a command line from an MCP client."""

import json
import logging
import os
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from .backend import Live, uuid


def diagnostic(session: Live, action: str, reason: str) -> None:
    """Record fixed categories only. Keep drafts, paths and subprocess output private."""
    tag = f"{session.agent}/{(uuid(session.uid) or 'unknown')[:8]}"
    _report(tag, action, reason, int(time.monotonic() // 60))


@lru_cache(maxsize=256)
def _report(tag: str, action: str, reason: str, minute: int) -> None:
    logging.getLogger(__name__).warning("%s %s: %s", tag, action, reason)


def cmux_path() -> str:
    """Include GUI and user installs when launchd supplies only system paths."""
    home = Path.home()
    bundle = "cmux.app/Contents/Resources/bin"
    return os.pathsep.join(
        (
            os.environ.get("PATH") or os.defpath,
            str(home / ".local/bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            str(home / "Applications" / bundle),
            f"/Applications/{bundle}",
        )
    )


def run(
    *args: str,
    cwd: Path | None = None,
    stdin: str = "",
    ok: tuple[int, ...] = (0,),
    extra_env: dict[str, str] | None = None,
) -> str:
    # Select the repository by its working directory even when started by a Git hook.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if args[0] in ("cmux", "agent-msg"):
        # cmux handles socket discovery and explicit CMUX_SOCKET_PATH overrides.
        env["PATH"] = cmux_path()
    if extra_env:
        env.update(extra_env)
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            input=stdin.encode(),
            capture_output=True,
            timeout=15,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"{args[0]} timed out. Check the session before retrying.") from None
    except OSError:
        raise ValueError(
            f"Cannot start {args[0]}. Check the local installation and directory."
        ) from None
    if result.returncode not in ok:
        raise ValueError(f"{args[0]} {args[1]} failed. Check the local CLI before retrying.")
    return result.stdout.decode(errors="replace")


def cmux(*args: str) -> dict[str, Any]:
    try:
        data = json.loads(run("cmux", *args))
    except ValueError as exc:
        raise ValueError("Cannot read cmux. Check that cmux is running and accessible.") from exc
    if not isinstance(data, dict) or "error" in data:
        raise ValueError("Unexpected cmux response.")
    return data


def rpc(method: str, **params: object) -> dict[str, Any]:
    return cmux("rpc", method, json.dumps(params))

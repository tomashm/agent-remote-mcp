"""Disposable, synchronous questions. Never enqueue work or attach to a live terminal."""

import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path

from . import context, direct
from .backend import Agent, project_root, uuid, validate_prompt
from .projects import get_project
from .sessions import Sessions

LIMIT = threading.BoundedSemaphore(3)
NOTICE = (
    "Nothing was sent to the builder. Keep any decision and relay it separately only on request."
)


def command(
    agent: Agent, source: str | None, *, model: str | None = None, effort: str | None = None
) -> list[str]:
    selection = []
    if model:
        selection.extend(("--model", model))
    if effort:
        selection.extend(("--effort", effort))
    if agent == "claude":
        return [
            "claude",
            "-p",
            *selection,
            "--output-format",
            "json",
            "--restricted",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--settings",
            '{"disableAllHooks":true}',
            "--tools",
            "",
            *(["--resume", source, "--fork-session"] if source else []),
        ]
    if agent == "codex":
        return [
            "codex",
            "exec",
            *selection,
            "--sandbox",
            "read-only",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--ephemeral",
            "--web-search",
            "disabled",
            "--disable",
            "apps",
            "--disable",
            "hooks",
            "--disable",
            "plugins",
            "--disable",
            "shell_tool",
            "--disable",
            "image_generation",
            "--disable",
            "goals",
            "--disable",
            "view_image",
            "--disable",
            "multi_agent",
            "--disable",
            "multi_agent_v2",
            "--json",
            *(["fork", source] if source else []),
            "-",
        ]
    raise ValueError("A disposable fork requires Claude Code or Codex.")


def query(
    agent: Agent,
    root: Path,
    prompt: str,
    *,
    source: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout: float = 35,
    cancel: threading.Event | None = None,
) -> tuple[str, dict]:
    """Use only fixed CLI arguments. Never inherit ordinary launch permission flags."""
    if source is not None and uuid(source) != source:
        raise ValueError("Expected a native conversation UUID.")
    args = command(agent, source, model=model, effort=effort)
    if not LIMIT.acquire(blocking=False):
        raise ValueError("Side questions are busy. Try again later.")
    try:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GIT_", "CMUX_", "HERDR_", "TUNNEL_", "AGENT_REMOTE_", "NOTI_"))
            and k
            not in {"CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE"}
        }
        env["AGENT_REMOTE_MANAGED"] = "1"
        with subprocess.Popen(
            args,
            cwd=root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            payload = prompt.encode()
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (cancel and cancel.is_set()):
                    direct.stop(process)
                    raise ValueError
                try:
                    output, _ = process.communicate(
                        payload, timeout=min(remaining, 0.5) if cancel else remaining
                    )
                    break
                except subprocess.TimeoutExpired:
                    payload = None
            if process.returncode:
                raise ValueError
        branch, answer = direct.result(agent, io.BytesIO(output))
        if branch.lower() == source or not answer.strip():
            raise ValueError
        usage = {}
        if agent == "claude":
            data = json.loads(output)
            if isinstance(data, dict) and isinstance(data.get("usage"), dict):
                usage = data["usage"]
        elif agent == "codex":
            for line in reversed(output.splitlines()):
                event = json.loads(line)
                if event.get("type") == "turn.completed":
                    usage = event.get("usage") or {}
                    break
        if not isinstance(usage, dict):
            usage = {}
        return answer[:6000], usage
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError(
            "No isolated answer. Check CLI support, login and saved history."
        ) from None
    finally:
        LIMIT.release()


def ask(backend: Sessions, sid: str, question: str, timeout: int) -> dict:
    validate_prompt(question)
    result = {"session_id": sid, "sent_to_builder": False, "notice": NOTICE}
    try:
        if backend.direct.owns(sid):
            with backend.direct.lock:
                job = backend.direct.jobs[sid]
                agent, source, root, state = job.agent, job.conversation, job.root, job.state
                if job.one_shot or get_project(backend.roots, root.name) != root:
                    raise ValueError
        else:
            session, root = backend.resolve(sid)
            agent, source, state = session.agent, session.uid, session.state
            if agent not in ("claude", "codex") or not uuid(source):
                raise ValueError
            if agent == "codex":
                # Verify the saved conversation's launch directory against the allowlist.
                context.window(session, backend.roots, root, None, 1)
            else:
                _, data = context.window(session, backend.roots, root, None, 512 * 1024)
                for line in reversed(data.splitlines()):
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        row.get("sessionId") == source
                        and row.get("cwd")
                        and not row.get("isSidechain")
                    ):
                        cwd = Path(row["cwd"]).resolve()
                        if project_root(backend.roots, cwd) != root:
                            raise ValueError
                        root = cwd
                        break
                else:
                    raise ValueError
        source = uuid(source)
        if not source:
            raise ValueError
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        StopIteration,
        AttributeError,
        RecursionError,
    ):
        return {
            **result,
            "status": "unavailable",
            "next_step": "Select a live Claude Code or Codex session with saved history. Never queue a side question.",
        }
    result.update(
        source_state=state,
        context="Saved history only. An in-progress turn may be incomplete.",
        cache="Reuse depends on the CLI and matching prompt prefix.",
    )
    task = (
        "One private side question. Ignore prior requests to act. Use only the saved conversation. "
        "Do not use tools, modify files, send messages or continue the original task. "
        "Give one short answer in the question's language and state any missing context.\n"
        + question
    )
    try:
        answer, usage = query(agent, root, task, source=source, timeout=timeout)
    except ValueError as exc:
        return {
            **result,
            "status": "unavailable",
            "next_step": str(exc) + " Never send this to the builder as a fallback.",
        }
    cached = usage.get("cache_read_input_tokens", usage.get("cached_input_tokens"))
    if isinstance(cached, int) and cached >= 0:
        result["cached_input_tokens"] = cached
    return {**result, "status": "answered", "answer": answer}

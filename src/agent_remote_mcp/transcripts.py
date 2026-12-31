"""Read only recent visible assistant text from the provider's own logs."""

import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path

from .backend import Agent, Live, uuid


def base_path(agent: Agent) -> Path:
    home = Path.home()
    return {
        "claude": Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")) / "projects",
        "codex": Path(os.environ.get("CODEX_HOME", home / ".codex")) / "sessions",
        "agy": home / ".gemini/antigravity-cli/brain",
    }[agent]


def claude_logs(ids: set[str]) -> dict[str, Path]:
    """Resolve only known live UUIDs, without deriving paths from project names."""
    paths = {}
    for project in base_path("claude").glob("*"):
        for uid in ids:
            candidate = project / f"{uid}.jsonl"
            if candidate.is_file():
                paths[uid] = candidate
    return paths


def claude_events(uid: str) -> Iterator[dict]:
    """Read recent main-thread events from the provider's own conversation file."""
    if not uuid(uid):
        return
    try:
        path = claude_logs({uid}).get(uid)
        if not path or path.resolve().parent != base_path("claude").resolve() / path.parent.name:
            return
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
                return
            stream.seek(max(0, info.st_size - 512 * 1024))
            if stream.tell():
                stream.readline(512 * 1024)
            lines = stream.read(512 * 1024).splitlines()
    except OSError:
        return
    for line in reversed(lines):
        try:
            row = json.loads(line)
            if (
                row.get("sessionId") == uid
                and not row.get("isSidechain")
                and row.get("type") in ("user", "assistant")
                and isinstance(row.get("message"), dict)
            ):
                yield row
        except (ValueError, AttributeError, TypeError):
            continue


def visible_text(agent: Agent, row: dict) -> str:
    if agent == "agy":
        return row.get("content", "") if row.get("type") == "PLANNER_RESPONSE" else ""
    if agent == "claude":
        if row.get("type") != "assistant" or row.get("isSidechain"):
            return ""
        message = row.get("message", {})
        kind = "text"
    else:
        message = row.get("payload", {})
        if row.get("type") != "response_item" or message.get("type") != "message":
            return ""
        kind = "output_text"
    if message.get("role") != "assistant":
        return ""
    return "\n".join(
        block["text"]
        for block in message.get("content", [])
        if isinstance(block, dict)
        and block.get("type") == kind
        and isinstance(block.get("text"), str)
    )


def recent_replies(session: Live, count: int, chars: int = 3000) -> list[dict]:
    path = session.transcript
    if path is None:
        return []
    base = base_path(session.agent)
    try:
        resolved = path.resolve(strict=True)
        if (
            not resolved.is_relative_to(base)
            or resolved.suffix != ".jsonl"
            or session.uid not in str(resolved.relative_to(base))
        ):
            return []
        with resolved.open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 512 * 1024))
            lines = stream.read(512 * 1024).splitlines()
    except OSError:
        return []
    replies = []
    for line in reversed(lines):
        try:
            item = json.loads(line)
            text = visible_text(session.agent, item)
        except (ValueError, TypeError, AttributeError):
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        replies.append(
            {
                "time": item.get("timestamp") or item.get("created_at"),
                "text": text[:chars],
                "truncated": len(text) > chars,
            }
        )
        if len(replies) == count:
            break
    return replies[::-1]

"""Bounded, on-demand evidence from the selected project's current conversations."""

import json
import os
import re
import stat
from pathlib import Path

from pydantic import BaseModel, Field, StrictBool

from . import cmux, transcripts
from .backend import Live, project_root, uuid
from .projects import get_project
from .sessions import Sessions


class ContextConfig(BaseModel, extra="forbid"):
    enabled: StrictBool = False
    projects: list[str] | None = None
    max_sessions: int = Field(default=12, ge=1, le=32, strict=True)
    scan_kib: int = Field(default=1024, ge=64, le=4096, strict=True)
    excerpt_chars: int = Field(default=400, ge=160, le=1000, strict=True)


def source(session: Live) -> Path:
    """Require the provider's own path for this exact live conversation."""
    uid = uuid(session.uid)
    if not uid:
        raise ValueError
    base = transcripts.base_path(session.agent).resolve(strict=True)
    path = session.transcript
    if session.agent == "claude":
        path = path or transcripts.claude_logs({uid}).get(uid)
        valid = path and path.name == f"{uid}.jsonl" and path.parent.parent == base
    elif session.agent == "codex":
        if not path:
            (path,) = base.glob(f"*/*/*/rollout-*-{uid}.jsonl")
        valid = path.name.startswith("rollout-") and path.name.endswith(f"-{uid}.jsonl")
    else:
        expected = base / uid / ".system_generated/logs/transcript_full.jsonl"
        path = path or expected
        valid = path == expected
    if not path or not valid or not path.is_relative_to(base) or path.resolve(strict=True) != path:
        raise ValueError
    return path


def window(
    session: Live, roots: dict[str, Path], root: Path, before: int | None, size: int
) -> tuple[int, bytes]:
    path = source(session)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError
        if session.agent == "codex":
            meta = json.loads(stream.readline(256 * 1024))
            data = meta["payload"]
            if (
                meta["type"] != "session_meta"
                or data["id"] != session.uid
                or project_root(roots, Path(data["cwd"]).resolve()) != root
            ):
                raise ValueError
        end = min(before, info.st_size) if before is not None else info.st_size
        start = max(0, end - size)
        stream.seek(max(0, start - 1))
        if start and stream.read(1) != b"\n":
            stream.readline(end - start)
        pos = stream.tell()
        # An oversized line must still let the next request move back.
        return (pos if pos < end else start), stream.read(end - pos)


def dialogue(session: Live, row: dict, roots: dict[str, Path], root: Path) -> tuple[str, str]:
    """Whitelist visible text blocks. Never return developer prompts, tools or reasoning."""
    agent = session.agent
    if agent == "claude" and (
        row.get("isSidechain")
        or row.get("isCompactSummary")
        or row.get("toolUseResult")
        or row.get("isMeta")
        or row.get("sessionId") != session.uid
        or not row.get("cwd")
        or project_root(roots, Path(row["cwd"]).resolve()) != root
    ):
        return "", ""
    answer = transcripts.visible_text(agent, row)
    if answer:
        return "assistant", answer
    if agent == "agy":
        if row["type"] == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
            return "user", row["content"]
        return "", ""
    if agent == "claude":
        if row["type"] != "user" or row.get("promptSource") not in (
            None,
            "typed",
            "queued",
            "system",
        ):
            return "", ""
        msg = row["message"]
        field = "text"
    else:
        if row["type"] != "response_item" or row["payload"].get("type") != "message":
            return "", ""
        msg = row["payload"]
        field = "input_text"
    if msg.get("role") not in ("user", "developer"):
        return "", ""
    blocks = msg.get("content", [])
    text = (
        blocks
        if isinstance(blocks, str)
        else "\n".join(b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == field)
    )
    # Use only the correlation ID from a hook. Resolve the body from authenticated mail.
    if "[cmux agent message" in text:
        return "relay", text
    if (
        msg["role"] != "user"
        or row.get("promptSource") == "system"
        or text.lstrip().startswith(
            (
                "<",
                "# AGENTS.md instructions",
                "Check your cmux inbox.",
                "You have a new agent message;",
            )
        )
    ):
        return "", ""
    return "user", text


def relay_mail(session: Live) -> dict[str, str]:
    if not session.terminal or session.terminal.adapter != "cmux":
        return {}
    surface = cmux.target(session)
    sender = os.environ.get("CMUX_SURFACE_ID") or cmux.external_inbox(create=False).get(
        "CMUX_SURFACE_ID"
    )
    if not sender:
        return {}
    return {
        m["id"]: m["body"]
        for m in cmux.inbox(surface)
        if m.get("sender_surface_id") == sender
        and m.get("recipient_surface_id") == surface
        and m.get("state") in ("read", "delivered")
    }


def search(
    backend: Sessions,
    config: ContextConfig,
    project: str,
    query: str,
    session_id: str | None,
    before: int | None,
    limit: int,
) -> dict:
    root = get_project(backend.roots, project)
    if config.projects is not None and project not in config.projects:
        raise ValueError("Conversation access is disabled for this project.")
    if before is not None and not session_id:
        raise ValueError("Use before with one exact session_id.")
    live, warnings = backend.external()
    sessions = sorted(
        (
            s
            for s, owner in live.values()
            if owner == root and (not session_id or s.id == session_id)
        ),
        key=lambda s: s.updated or "",
        reverse=True,
    )
    results = []
    pages: dict[str, int] = {}
    missing = []
    pattern = re.compile(re.escape(query.strip()), re.IGNORECASE)

    def add(
        sid: str,
        role: str,
        text: str,
        at: str | None,
        offset: int,
        truncated: bool = False,
        end: int | None = None,
    ) -> None:
        if not role or not isinstance(text, str) or not text.strip():
            return
        if role == "user":
            text = text.partition(
                "\n\nWithin the user's scope, investigate, choose safe defaults,"
            )[0]
        match = pattern.search(text)
        if not match:
            return
        width = config.excerpt_chars
        left = max(0, match.start() - (width - len(match[0])) // 2)
        results.append(
            {
                "session_id": sid,
                "role": role,
                "time": at if isinstance(at, str) else None,
                "text": text[left : left + width],
                "truncated": truncated or len(text) > width,
                "offset": offset,
                "end": end or offset + 1,
            }
        )

    for session in sessions[: config.max_sessions]:
        try:
            start, buf = window(session, backend.roots, root, before, config.scan_kib * 1024)
        except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
            missing.append(session.id)
            continue
        pages[session.id] = start
        mail = None
        pos = start + len(buf)
        for line in reversed(buf.splitlines(keepends=True)):
            pos -= len(line)
            try:
                row = json.loads(line)
                role, text = dialogue(session, row, backend.roots, root)
                at = row.get("timestamp") or row.get("created_at")
                if role == "relay":
                    if mail is None:
                        mail = relay_mail(session)
                    ids = re.findall(r"(?m)^Message id: ([a-f0-9-]{36})$", text)
                    bodies = [mail[uid] for uid in ids if uid in mail]
                    add(session.id, role, "\n\n".join(bodies), at, pos, end=pos + len(line))
                else:
                    add(session.id, role, text, at, pos, end=pos + len(line))
            except (ValueError, KeyError, AttributeError, TypeError, RecursionError, OSError):
                continue
    managed = backend.direct.conversations(root, session_id)
    for sid, entries in managed.items():
        pages[sid] = 0
        for entry in reversed(entries):
            if before is None or entry["offset"] < before:
                add(sid, **entry)
    if session_id and not sessions and not managed:
        raise ValueError("No matching live session in this project.")
    results.sort(key=lambda r: r["time"] or "", reverse=True)
    for hit in results[limit:]:
        sid = hit["session_id"]
        pages[sid] = max(pages[sid], hit["end"])
    for hit in results[:limit]:
        del hit["end"]
    if len(sessions) > config.max_sessions:
        warnings.append("Session limit reached. Narrow by session_id from list_sessions.")
    if missing:
        warnings.append("Some live sessions have no verified conversation log.")
    return {
        "project": project,
        "matches": results[:limit],
        "warnings": warnings,
        "unavailable": missing,
        "older": [{"session_id": sid, "before": pos} for sid, pos in pages.items() if pos],
    }

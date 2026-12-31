"""Deliver one correction to a running agent. Never send Enter or retry a write."""

import json
import os
import stat
import time
import unicodedata
from pathlib import Path

from . import cmux, codex, context, herdr, transcripts
from .backend import (
    DeliveryUnconfirmed,
    Live,
    choice_visible,
    startup_prompt,
    validate_prompt,
    visible_prompt,
)
from .decisions import Decisions
from .local import run


def shortcut(session: Live) -> tuple[str, ...]:
    if session.agent == "claude":
        config = transcripts.base_path("claude").parent
        if not (config / "keybindings.json").exists():
            return ("ctrl+x", "ctrl+s")
    elif session.agent == "agy":
        config = transcripts.base_path("agy").parent
        settings = config / "settings.json"
        # Alternate submit reverses the configured queue behavior. Never use an
        # Enter-based override, which a terminal could encode as plain Enter.
        if not (config / "keybindings.json").exists() and (
            not settings.exists() or "queuedMessages" not in settings.read_text()
        ):
            return ("alt+m",)
    raise ValueError("Cannot verify a safe Send Now shortcut with these CLI settings.")


def check_prompt(session: Live, draft: str) -> int:
    terminal = session.terminal
    if not terminal:
        raise ValueError("An interactive agent is required.")
    if terminal.adapter == "cmux":
        info = cmux.input_state(session)
        if (
            not cmux.foreground(session)
            or cmux.dialog(info)
            or (not draft and (info.get("blocks_typing") or info.get("state") == "draft"))
            or (draft and info.get("draft_length", len(draft)) != len(draft))
        ):
            raise ValueError("Cannot verify an unblocked foreground prompt.")
        view = run("cmux", "read-screen", "--surface", terminal.target)
    else:
        herdr.checked_pane(session)
        view = herdr.prompt_view(session)
    if session.agent == "claude":
        composer = cmux.claude_composer(view)
        if not composer or composer[0] != draft:
            raise ValueError("Cannot verify a single-line Claude prompt.")
        return composer[1]
    if (
        choice_visible(view)
        or startup_prompt(view)
        or (
            visible_prompt("agy", view) != draft and not (not draft and cmux.agy_prompt_empty(view))
        )
    ):
        raise ValueError("A prompt, draft or dialog prevents safe steering.")
    return max(map(len, view.splitlines()), default=0)


def recorded(
    session: Live, text: str, root: Path, roots: dict[str, Path], before: os.stat_result
) -> bool:
    """Only count a new, exact user entry. An echo, enqueue event or reply is insufficient."""
    path = context.source(session)
    for attempt in range(16):
        info = path.stat()
        if not os.path.samestat(info, before) or info.st_size < before.st_size:
            return False
        if info.st_size > before.st_size:
            pos, data = context.window(
                session, roots, root, None, min(info.st_size - before.st_size, 512 * 1024)
            )
            if pos >= before.st_size:
                for line in data.splitlines():
                    try:
                        if context.dialogue(session, json.loads(line), roots, root) == (
                            "user",
                            text,
                        ):
                            return True
                    except (ValueError, KeyError, AttributeError, TypeError):
                        continue
        if attempt < 15:
            time.sleep(0.2)
    return False


def submit(inbox: Decisions, session: Live, root: Path, text: str) -> os.stat_result:
    terminal = session.terminal
    if not terminal:
        raise ValueError("Steering requires a live interactive terminal.")
    keys = shortcut(session)
    width = check_prompt(session, "")
    if sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text) > width - 5:
        raise ValueError("Use a shorter correction that fits on one terminal line.")
    try:
        before = context.source(session).stat()
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid():
            raise ValueError
    except (OSError, ValueError) as exc:
        raise ValueError("Cannot verify the session transcript for a receipt.") from exc
    try:
        if terminal.adapter == "cmux":
            run("cmux", "send", "--surface", terminal.target, "--paste", "--", text)
        else:
            run("herdr", "pane", "send-text", terminal.target, "\x1b[200~" + text + "\x1b[201~")
        time.sleep(0.25)
        current, owner = inbox.backend.resolve(session.id)
        if (
            current.state != "working"
            or not current.can_send
            or owner != root
            or current.pid != session.pid
            or current.terminal != terminal
            or (root.name, session.id) in inbox.pending()
        ):
            raise DeliveryUnconfirmed
        check_prompt(current, text)
        if terminal.adapter == "cmux":
            for key in keys:
                run("cmux", "send-key", "--surface", terminal.target, key)
        else:
            run("herdr", "agent", "send-keys", terminal.target, *keys)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DeliveryUnconfirmed from exc
    return before


def send(inbox: Decisions, session_id: str, text: str) -> dict:
    text = text.strip()
    validate_prompt(text)
    if not text.isprintable() or text.startswith(("/", "!", "<")):
        raise ValueError("Use one plain line without commands.")
    backend = inbox.backend
    receipt = {"session_id": session_id}
    try:
        with backend._command_lock:
            session, root = backend.resolve(session_id)
            if (
                session.state != "working"
                or not session.can_send
                or (root.name, session_id) in inbox.pending()
            ):
                raise ValueError(
                    "Steering requires a working agent without a pending decision or permission."
                )
            if session.agent == "codex":
                if not session.loaded:
                    raise ValueError("Steering requires a loaded Codex app-server thread.")
                turn = codex.steer(session, text)
                return {**receipt, "delivery": "accepted", "turn_id": turn}
            before = submit(inbox, session, root, text)
        try:
            if recorded(session, text, root, backend.roots, before):
                return {**receipt, "delivery": "recorded"}
        except (OSError, ValueError):
            pass
    except DeliveryUnconfirmed:
        pass
    return {
        **receipt,
        "delivery": "unknown",
        "delivery_note": "Check the session and draft. Do not resend. Delivery unconfirmed.",
    }

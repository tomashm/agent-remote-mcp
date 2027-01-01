"""Read-only diagnostics. A screen can identify a blocker, never prove delivery."""

import re

from . import cmux, herdr
from .backend import Live, choice_visible, startup_prompt, visible_prompt
from .local import diagnostic


def inspect(session: Live, *, reveal: bool = False) -> tuple[dict, str | None]:
    attempts = []
    report = {"attempts": attempts, "observed_state": "unknown"}
    terminal = session.terminal
    if not terminal:
        attempts.append("native session lookup")
        report["next_step"] = "No bound terminal. Check native replies. Do not resend."
        return report, None

    view = ""
    adapter = cmux if terminal.adapter == "cmux" else herdr
    attempts.append(f"{terminal.adapter} screen")
    try:
        view = adapter.screen(session) or ""
    except (ValueError, OSError, KeyError, TypeError):
        pass
    if not view.strip():
        # Alternative captures are used only for classification, never returned as raw text.
        reveal = False
        try:
            if terminal.adapter == "cmux":
                attempts.append("cmux render grid")
                view = cmux.rendered_screen(session)
            else:
                attempts.append("Herdr ANSI view")
                view = herdr.prompt_view(session)
        except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError):
            pass
    if not view.strip():
        if terminal.adapter == "cmux":
            try:
                info = cmux.input_state(session)
                if cmux.confirmed_agent(session, info):
                    if cmux.dialog(info):
                        report.update(
                            observed_state="needs_input",
                            needs_user="terminal prompt",
                            next_step="Leave the prompt for the user. Never select or approve.",
                        )
                        return report, None
                    if info.get("state") == "draft" or info.get("blocks_typing"):
                        report.update(
                            needs_user="possible draft",
                            next_step="Preserve the draft. Check the session before continuing.",
                        )
                        return report, None
            except (ValueError, OSError, KeyError, TypeError):
                pass
        report["next_step"] = "No verified screen. Check the original session before retrying."
        return report, None

    choice = choice_visible(view)
    prompt = visible_prompt(session.agent, view)
    if choice or session.state == "needs_input" or (prompt is None and startup_prompt(view)):
        report["observed_state"] = "needs_input"
        report["needs_user"] = startup_prompt(view) or "agent input"
        report["next_step"] = "Leave the prompt for the user. Never select or approve."
    elif re.search(r"(?i)\besc (?:to )?interrupt\b", view):
        report["observed_state"] = "working"
        report["next_step"] = "Wait for the agent. A busy screen is not a delivery receipt."
    elif terminal.adapter == "cmux" and cmux.idle_prompt(session, view):
        report["observed_state"] = "idle"
        report["next_step"] = "Check for a receipt. Only a verified queued message may be nudged."
    elif prompt == "" and terminal.adapter == "herdr":
        report["observed_state"] = "idle"
        report["next_step"] = "Check replies. Never resubmit an uncertain Herdr prompt."
    elif prompt:
        reveal = False
        report["needs_user"] = "possible draft"
        report["next_step"] = "Preserve the draft. Check the session before continuing."
    else:
        report["next_step"] = "Screen inconclusive. Verify the original session before retrying."
    return report, view if reveal else None


def apply(session: Live, row: dict, *, reveal: bool = False) -> None:
    report, screen = inspect(session, reveal=reveal)
    row["recovery"] = report
    state = report["observed_state"]
    if state == "needs_input":
        row.update(state=state, can_send=False, can_interrupt=False)
    elif row.get("state") == "unknown" and state != "unknown":
        row.update(state=state, can_interrupt=False)
    if reveal:
        row["screen"] = screen
        if screen is None:
            reason = "No bound terminal." if not session.terminal else "No verified screen capture."
            diagnostic(session, "screen", report.get("needs_user") or reason)

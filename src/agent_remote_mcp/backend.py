"""Shared session identity, project boundaries and terminal capabilities."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

type Agent = Literal["claude", "codex", "agy"]
type State = Literal["working", "idle", "needs_input", "unknown", "failed", "interrupted"]
type Adapter = Literal["cmux", "herdr"]

AGENTS: dict[str, Agent] = {
    "claude": "claude",
    "claude code": "claude",
    "codex": "codex",
    "antigravity": "agy",
    "agy": "agy",
}


def project_root(roots: dict[str, Path], cwd: Path) -> Path | None:
    """The closest configured Git root owns nested sessions. Other paths must match exactly."""
    for parent in (cwd, *cwd.parents):
        if roots.get(parent.name) == parent and (parent == cwd or (parent / ".git").exists()):
            return parent
    return None


def validate_prompt(text: str) -> None:
    if not text.strip() or any(ord(c) < 32 and c not in "\n\t" or ord(c) == 127 for c in text):
        raise ValueError("Send nonempty text without terminal control characters.")


def visible_prompt(agent: Agent, viewport: str) -> str | None:
    """An absent prompt is distinct from an empty one."""
    marker = {"claude": "❯", "codex": "›", "agy": ">"}[agent]
    below = ""
    for line in reversed(viewport.splitlines()):
        line = line.lstrip()
        if line.startswith(marker):
            value = line[1:].strip()
            # A multiline draft may start with a blank line above its continuation.
            if not value and below and not below.startswith("─"):
                return None
            return value
        below = line
    return None


def choice_visible(viewport: str) -> bool:
    """Require both a selected option and live navigation hints below it."""
    lines = viewport.rstrip().splitlines()[-24:]
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index].strip()
        if line.startswith(("›", "❯", ">", "●", "▶", "▸")):
            footer = " ".join(lines[index + 1 :]).lower()
            selection = re.search(r"enter (?:to )?(?:confirm|select|submit)", footer)
            cancel = re.search(r"esc (?:to )?(?:cancel|exit|go back)", footer)
            numbered = re.match(r"^[›❯>▶▸]\s*\d+[.)]\s", line)
            return bool(
                (selection and (cancel or "navigate" in footer or "↑" in footer))
                or (numbered and (selection or cancel))
            )
    return False


def uuid(value: object) -> str | None:
    if isinstance(value, str):
        try:
            return str(UUID(value))
        except ValueError:
            return None
    return None


def timestamp(seconds: float | None = None) -> str:
    moment = datetime.now(UTC) if seconds is None else datetime.fromtimestamp(seconds, UTC)
    return moment.isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class Terminal:
    adapter: Adapter
    target: str
    workspace: str
    can_prompt: bool
    own: bool = False
    launch_cwd: Path | None = None
    tty: str | None = None
    recovered: bool = False
    workspace_id: str | None = None


@dataclass(frozen=True)
class Live:
    """A verified external session. Only a terminal or a loaded Codex thread accepts input."""

    agent: Agent
    uid: str
    cwd: Path
    title: str
    state: State
    updated: str | None = None
    transcript: Path | None = None
    pid: int | None = None
    terminal: Terminal | None = None
    loaded: bool = False

    @property
    def id(self) -> str:
        return f"{self.agent}/{self.uid}"

    @property
    def can_send(self) -> bool:
        if self.state == "needs_input" or (self.terminal and self.terminal.own):
            return False
        return self.loaded or bool(self.terminal and self.terminal.can_prompt)

    @property
    def can_interrupt(self) -> bool:
        return self.state == "working" and (not self.terminal.own if self.terminal else self.loaded)

    def summary(self, root: Path) -> dict:
        return {
            "id": self.id,
            "agent": self.agent,
            "project": root.name,
            "directory": str(self.cwd.relative_to(root)),
            "workspace": self.terminal.workspace if self.terminal else None,
            "title": self.title[:100],
            "state": self.state,
            "updated": self.updated,
            "can_send": self.can_send,
            "can_interrupt": self.can_interrupt,
            "has_screen": self.terminal is not None,
        }

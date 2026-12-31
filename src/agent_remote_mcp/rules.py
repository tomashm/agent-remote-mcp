"""Private working preferences for new agents and the isolated coordinator."""

import os
import re
import stat
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .backend import Agent, validate_prompt
from .config import private_config

SECRET = re.compile(
    r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY|\bbearer\s+[\w.-]{12,}|"
    r"\b(?:password|passord|api[_ -]?key|secret|token)\s*[:=]\s*\S+"
)

HEADER = "[Working rules]\n"
TASK = "\n\n[Task]\n"
INBOX = "\n\nIf you need a user decision, before opening a menu run "


type Autonomy = Literal["cautious", "normal", "independent"]
PROMPTS: dict[Autonomy, str] = {
    "cautious": "Investigate first. Ask before making changes the user did not explicitly request.",
    "normal": "Handle routine, reversible steps. Ask before consequential choices.",
    "independent": "Take initiative within scope. Resolve blockers and keep working while awaiting approval.",
}


class Settings(BaseModel, extra="forbid"):
    autonomy: Autonomy | None = None
    rules: str = ""
    projects: dict[str, str] = {}

    def text(self, project: str | None, agent: Agent | None = None) -> str:
        text = (self.rules + "\n" + (self.projects.get(project, "") if project else "")).strip()
        if SECRET.search(text) or len(text) > 1000:
            raise ValueError("Check rules.toml for credentials or more than 1000 characters.")
        if self.autonomy:
            text = PROMPTS[self.autonomy] + "\n" + text
        if not text:
            return ""
        validate_prompt(text)
        known = (
            {comparison_key(line) for line in global_instructions(agent).splitlines()}
            if agent
            else set()
        )
        result = []
        for line in text.splitlines():
            key = comparison_key(line)
            if key and key not in known:
                known.add(key)
                result.append(line.strip())
        return "\n".join(result)


def load_rules() -> Settings:
    return private_config("rules", Settings) or Settings()


def read_rules(directory: Path, name: str, *, private: bool = False) -> str:
    folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    finally:
        os.close(folder)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_mode & (0o077 if private else 0o022)
        ):
            raise ValueError("Unsafe instruction file.")
        data = file.read(32769)
        if len(data) > 32768 or b"\0" in data:
            raise ValueError("Invalid or oversized instruction file.")
        text = data.decode()
        if SECRET.search(text):
            raise ValueError("Possible credential in instructions.")
        return text


def global_instructions(agent: Agent) -> str:
    """Compare local CLI instructions only. Never copy them into a prompt."""
    home = Path.home()
    if agent == "codex":
        folder = Path(os.environ.get("CODEX_HOME", home / ".codex"))
        paths = [folder / "AGENTS.override.md", folder / "AGENTS.md"]
    elif agent == "claude":
        paths = [Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")) / "CLAUDE.md"]
    else:
        paths = [home / ".gemini/GEMINI.md"]
    for path in paths:
        try:
            target = path.resolve(strict=True)
            text = read_rules(target.parent, target.name)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return ""
        if text.strip():
            return text
    return ""


def comparison_key(line: str) -> str:
    return re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", " ".join(line.split()))


def launch_prompt(project: str, agent: Agent, task: str, decision_cli: str | None = None) -> str:
    rules = load_rules().text(project, agent)
    if decision_cli:
        task += (
            f"{INBOX}`{decision_cli}` with JSON on stdin containing question, options (or []), "
            "optional recommendation and needs_local_presence for physical steps. "
            "Wait for the answer. Keep secrets out. Never infer permission or bypass local approvals."
        )
    return HEADER + rules + TASK + task if rules else task


def original_task(text: str) -> str:
    """Keep only the task in titles and conversation searches, including older launches."""
    if text.startswith(HEADER):
        _, marker, task = text.partition(TASK)
        if marker:
            text = task
    text = text.partition(INBOX)[0]
    return text.partition("\n\nWithin the user's scope, investigate, choose safe defaults,")[0]

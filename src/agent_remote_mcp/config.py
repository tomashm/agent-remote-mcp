"""Private settings read once when the local operator starts the server."""

import os
import stat
import sys
import tomllib
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, RootModel, StrictBool, field_validator

from .backend import Agent


def private_config[T: BaseModel](name: str, schema: type[T]) -> T | None:
    path = Path.home() / ".config/agent-remote-mcp" / f"{name}.toml"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"Expected a private file owned by you at {path} (mode 600).")
        try:
            return schema.model_validate(tomllib.load(file))
        except ValueError:
            raise ValueError(f"Invalid {name} configuration at {path}.") from None


type HelperSession = Annotated[str, Field(pattern=r"^(claude|codex|agy)/[\w:./-]+$")]


class Helpers(BaseModel, extra="forbid"):
    computer_use: StrictBool = True
    screen_helpers: tuple[Agent, ...] | tuple[HelperSession, ...] = ("claude", "codex", "agy")
    prefer_claude_chrome: StrictBool = True
    guide_agents: StrictBool = False
    one_shot_minutes: int = Field(default=60, ge=1, le=10080, strict=True)
    idle_minutes: int | None = Field(default=None, ge=1, le=10080, strict=True)

    @field_validator("screen_helpers")
    @classmethod
    def distinct_helpers(cls, helpers: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(helpers)) != len(helpers):
            raise ValueError("List each screen helper once.")
        return helpers

    def instructions(self) -> str:
        guide = (
            "Try normal delivery first. If blocked, use the active terminal adapter's safe input "
            "path if available (cmux or Herdr). No tmux is required. Never resend a queued task, "
            "submit a draft or decide a menu choice for the user."
        )
        if self.computer_use:
            if self.screen_helpers:
                guide += (
                    " An inconclusive send can automatically request a screen inspection. "
                    "If recovery.helper_session_id is present, wait for that session before "
                    "asking another helper. An observation cannot confirm delivery."
                )
            guide += (
                " If the user is away and these paths cannot unblock the session, use ask_helper "
                "with an existing agent with computer use or start one with spawn_agent only within the user's "
                "authorization. Verify screen access first. Never bypass local approvals or sign-in."
            )
            if self.prefer_claude_chrome:
                guide += " For browser work prefer a Claude agent with Chrome integration when available."
        return guide


class SpawnOptions(BaseModel, extra="forbid"):
    extra_args: tuple[str, ...] = ()
    skip_permissions: StrictBool = False


SKIP_PERMISSIONS: dict[Agent, str] = {
    "claude": "--dangerously-skip-permissions",
    "codex": "--dangerously-bypass-approvals-and-sandbox",
    "agy": "--dangerously-skip-permissions",
}


def skips_permissions(agent: Agent, args: tuple[str, ...]) -> bool:
    return SKIP_PERMISSIONS[agent] in args or (agent == "codex" and "--yolo" in args)


def load_spawn_args() -> dict[Agent, tuple[str, ...]]:
    config = private_config("spawn", RootModel[dict[Agent, SpawnOptions]])
    result: dict[Agent, tuple[str, ...]] = {}
    if config is None:
        return result
    for agent, options in config.root.items():
        args = options.extra_args
        reserved = {"--", "-", "--input-format", "--output-format", "--resume", "--continue"}
        if agent == "codex":
            reserved.update({"--json", "--cd", "-C", "--last"})
        else:
            reserved.update({"-r", "-c", "-p", "--print", "--conversation", "--prompt"})
        if agent == "agy":
            reserved.update({"-i", "--prompt-interactive"})
        if (args and not args[0].startswith("-")) or any(
            "\0" in arg or arg.partition("=")[0] in reserved for arg in args
        ):
            raise ValueError(f"Invalid or reserved arguments in spawn.toml for {agent}.")
        bypass = skips_permissions(agent, args)
        if options.skip_permissions and not bypass:
            args = (*args, SKIP_PERMISSIONS[agent])
        if options.skip_permissions or bypass:
            print(f"Warning: {agent} will skip permission checks.", file=sys.stderr)
        result[agent] = args
    return result

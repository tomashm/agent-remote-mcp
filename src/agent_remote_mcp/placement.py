"""Choose an existing cmux window or Herdr workspace without changing focus."""

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from . import cmux, herdr
from .backend import Adapter, Live, project_root, uuid
from .config import private_config
from .projects import checkout, repository


class Policy(BaseModel, extra="forbid"):
    mode: Literal["context", "default"] = "context"
    related: list[set[str]] = []
    cmux: dict[str, str] = {}
    herdr: dict[str, str] = {}


@dataclass(frozen=True)
class Destination:
    id: str | None
    reason: str

    def receipt(self, result: dict) -> dict:
        return {**result, "placement_id": self.id, "placement_reason": self.reason}


def rank(
    root: Path,
    roots: dict[str, Path],
    sessions: list[tuple[Live, str]],
    active: str | None,
    parent: str | None,
    mission: tuple[str, ...],
    related: list[set[str]],
) -> Destination:
    default = Destination(active, "last_active" if active else "default")
    repo = repository(root)
    same: Counter[str] = Counter()
    nearby: Counter[str] = Counter()
    family = set().union(*(group for group in related if root.name in group))
    for sid in (parent, *mission):
        if not sid:
            continue
        matches = {
            window
            for s, window in sessions
            if s.id == sid and (project_root(roots, s.cwd) or checkout(repo, s.cwd))
        }
        if matches:
            return (
                Destination(matches.pop(), "parent" if sid == parent else "mission")
                if len(matches) == 1
                else default
            )
    counts_by_id = Counter(s.id for s, _ in sessions)
    for session, window in sessions:
        if counts_by_id[session.id] != 1:
            continue
        cwd = session.cwd
        owner = project_root(roots, cwd)
        if checkout(repo, cwd):
            same[window] += 1
        elif owner and (owner.name in family or root in owner.parents or owner in root.parents):
            nearby[window] += 1
    for counts, reason in ((same, "project"), (nearby, "related")):
        if counts:
            best = counts.most_common(2)
            if len(best) == 2 and best[0][1] == best[1][1]:
                return default
            return Destination(best[0][0], reason)
    return default


def choose(
    adapter: Adapter,
    root: Path,
    roots: dict[str, Path],
    parent: str | None = None,
    mission: tuple[str, ...] = (),
    live: list[Live] | None = None,
) -> Destination:
    policy = private_config("placement", Policy) or Policy()
    try:
        if adapter == "cmux":
            windows = cmux.cmux("tree", "--all", "--json", "--id-format", "uuids")["windows"]
            containers = {
                uuid(ws["id"]): uuid(w["id"])
                for w in windows
                if uuid(w["id"])
                for ws in w["workspaces"]
                if uuid(ws["id"])
            }
            ids = {uuid(w["id"]) for w in windows if uuid(w["id"])}
            focused = {uuid(w["id"]) for w in windows if w.get("key")} or {
                uuid(w["id"]) for w in windows if w.get("active")
            }
            override = uuid(policy.cmux.get(root.name))
        else:
            windows = herdr.command("workspace", "list")["workspaces"]
            ids = {w["workspace_id"] for w in windows if re.fullmatch(r"w\d+", w["workspace_id"])}
            containers = {wid: wid for wid in ids}
            focused = {w["workspace_id"] for w in windows if w.get("focused")}
            override = policy.herdr.get(root.name)
    except (ValueError, OSError, KeyError, AttributeError, TypeError):
        return Destination(None, "offline" if adapter == "herdr" else "default")
    active = next(iter(focused)) if len(focused) == 1 and focused <= ids else None
    if override and override in ids:
        return Destination(override, "configured")
    default = Destination(active, "last_active" if active else "default")
    if policy.mode == "default" or not containers:
        return default
    try:
        rows = (
            live
            if live is not None
            else (cmux.discover() if adapter == "cmux" else herdr.discover())
        )
    except (ValueError, OSError, KeyError, AttributeError, TypeError):
        return default
    sessions = [
        (row, dest)
        for row in rows
        if row.terminal
        and not row.terminal.recovered
        and (dest := containers.get(row.terminal.workspace_id))
    ]
    return rank(root, roots, sessions, active, parent, mission, policy.related)

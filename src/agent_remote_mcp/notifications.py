"""One-shot completion alerts with destinations chosen only by the local operator."""

import json
import os
import stat
import subprocess
import sys
import threading
import tomllib
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, field_validator

from .sessions import Sessions


class Command(BaseModel, extra="forbid"):
    type: Literal["command"]
    argv: list[str] = Field(min_length=1)
    stdin: str = "{message}"

    @field_validator("argv")
    @classmethod
    def absolute_path(cls, argv: list[str]) -> list[str]:
        if not Path(argv[0]).is_absolute():
            raise ValueError("Use an absolute executable path.")
        return argv


class Pushover(BaseModel, extra="forbid"):
    type: Literal["pushover"]
    user_key: SecretStr = Field(min_length=1)
    app_token: SecretStr = Field(min_length=1)


class Ntfy(BaseModel, extra="forbid"):
    type: Literal["ntfy"]
    server_url: str
    topic: str = Field(min_length=1)
    token: SecretStr | None = None


class Webhook(BaseModel, extra="forbid"):
    type: Literal["webhook"]
    url: str
    token: SecretStr | None = None


type Destination = Annotated[Command | Pushover | Ntfy | Webhook, Field(discriminator="type")]


class Config(BaseModel, extra="forbid"):
    enabled: bool = True
    notify_on_input: bool = False
    notifiers: list[Destination] = Field(min_length=1)


def load_config() -> Config | None:
    path = Path.home() / ".config/agent-remote-mcp/notifications.toml"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"Expected a private file owned by you at {path} (mode 600).")
        try:
            config = Config.model_validate(tomllib.load(file))
        except ValueError:
            raise ValueError(f"Invalid notifications configuration at {path}.") from None
    return config if config.enabled else None


def post(url: str, payload: dict[str, str], token: SecretStr | None = None) -> bytes:
    target = urlsplit(url)
    if not target.hostname or target.username is not None or target.fragment:
        raise ValueError("Invalid notifier URL.")
    if target.scheme == "https":
        conn = HTTPSConnection(target.hostname, target.port, timeout=8)
    elif target.scheme == "http" and target.hostname in ("127.0.0.1", "::1", "localhost"):
        conn = HTTPConnection(target.hostname, target.port, timeout=8)
    else:
        raise ValueError("Use HTTPS or loopback HTTP for notifications.")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token.get_secret_value()
    path = target.path or "/"
    if target.query:
        path += "?" + target.query
    try:
        conn.request("POST", path, json.dumps(payload).encode(), headers)
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise ValueError("Notification rejected.")
        return response.read(8192)
    finally:
        conn.close()


def send(destination: Destination, title: str, message: str) -> None:
    data = {"title": title, "message": message}
    if isinstance(destination, Command):
        program, *args = destination.argv
        subprocess.run(
            [program, *(arg.format_map(data) for arg in args)],
            input=destination.stdin.format_map(data).encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            timeout=10,
            check=True,
        )
    elif isinstance(destination, Pushover):
        result = post(
            "https://api.pushover.net/1/messages.json",
            {
                **data,
                "token": destination.app_token.get_secret_value(),
                "user": destination.user_key.get_secret_value(),
            },
        )
        if json.loads(result)["status"] != 1:
            raise ValueError("Pushover rejected the alert.")
    elif isinstance(destination, Ntfy):
        post(
            destination.server_url.rstrip("/") + "/",
            {**data, "topic": destination.topic},
            destination.token,
        )
    else:
        post(destination.url, data, destination.token)


def alert(details: dict) -> tuple[str, str]:
    title = " ".join(details["title"].split())[:100] or details["agent"]
    if direct := details.get("direct_replies"):
        # cmux lists inbox messages newest first.
        state, summary = "replied", direct[0]["text"]
    elif details.get("delivery") == "failed":
        state, summary = "failed", "Message delivery failed."
    else:
        state, summary = details["state"], details.get("error") or ""
        replies = details["replies"]
        if not summary and replies and replies[-1].get("source") != "terminal":
            summary = replies[-1]["text"]
    return f"{title} · {state}", " ".join(summary.split())[:240] or state


@dataclass
class Watch:
    working: bool = False
    misses: int = 0

    def observe(self, details: dict) -> None:
        if details["state"] == "working" and details.get("delivery") in (None, "delivered", "read"):
            self.working = True


class Notifications:
    def __init__(self, backend: Sessions, config: Config):
        self.backend = backend
        self.config = config
        self.watches: dict[tuple[str, str | None], Watch] = {}
        self.needs_input: set[str] = set()
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def watch(self, session_id: str, message_id: str | None) -> dict:
        key = (session_id, message_id.lower() if message_id else None)
        details = self.backend.read(session_id, 1, False, message_id)
        with self.lock:
            self.watches.setdefault(key, Watch()).observe(details)
        return {"session_id": session_id, "message_id": message_id, "watching": True}

    def run(self) -> None:
        while not self.stopped.wait(3):
            try:
                self.check()
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                print("Notification check failed. Will retry.", file=sys.stderr)

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=2)

    def check(self) -> None:
        with self.lock:
            pending = self.watches.copy()
        sent = set()
        for key, watch in pending.items():
            if self.stopped.is_set():
                return
            session_id, message_id = key
            try:
                details = self.backend.read(session_id, 1, False, message_id)
            except (OSError, ValueError, KeyError, TypeError):
                watch.misses += 1
                if watch.misses < 3:
                    continue
                with self.lock:
                    self.watches.pop(key, None)
                print("Notification watch lost its session.", file=sys.stderr)
                continue
            watch.misses = 0
            state = details["state"]
            watch.observe(details)
            finished = watch.working and state in ("idle", "needs_input", "failed", "interrupted")
            answered = details.get("direct_replies") or details.get("delivery") == "failed"
            if not answered and not finished:
                continue
            with self.lock:
                self.watches.pop(key, None)
            if answered or state != "interrupted":
                self.deliver(details)
                sent.add(session_id)
        if self.config.notify_on_input and not self.stopped.is_set():
            sessions, warnings = self.backend.list_sessions(False)
            current = {s["id"] for s in sessions if s["state"] == "needs_input"}
            for session_id in current - self.needs_input - sent:
                try:
                    details = self.backend.read(session_id, 1, False, None)
                except (OSError, ValueError, KeyError, TypeError):
                    current.discard(session_id)
                    continue
                if details["state"] == "needs_input":
                    self.deliver(details)
            if warnings:
                current |= self.needs_input - {s["id"] for s in sessions}
            self.needs_input = current

    def deliver(self, details: dict) -> None:
        title, message = alert(details)
        for destination in self.config.notifiers:
            if self.stopped.is_set():
                return
            try:
                send(destination, title, message)
            except (
                OSError,
                HTTPException,
                subprocess.SubprocessError,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
            ):
                # Provider exceptions can contain credentials, command arguments or session text.
                print(f"Notification failed ({destination.type}).", file=sys.stderr)

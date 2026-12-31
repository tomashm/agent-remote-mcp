"""Immediate and completion alerts with destinations chosen by the local operator."""

import json
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, StrictBool, field_validator

from .backend import timestamp, validate_prompt
from .config import private_config
from .sessions import Sessions

FOLLOW_THROUGH = (
    "When you expect a reply, follow up automatically. Use wait_for_session or your own "
    "wait function, then call read_session. Never ask the user to remind you. "
    "If you cannot follow up automatically, tell the user."
)


class Command(BaseModel, extra="forbid"):
    type: Literal["command"]
    argv: list[str] = Field(min_length=1)
    stdin: str = "{message}"
    allow_manual: StrictBool = False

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
    notify_on_attention: StrictBool = False
    attention_delay_seconds: int = Field(default=60, ge=0, le=86400, strict=True)
    notify_on_failure: StrictBool | None = None
    # Older configurations still enable event tracking, never success pushes.
    notify_on_completion: StrictBool = False
    notify_on_delivery: StrictBool = False
    auto_wake: StrictBool = True
    notifiers: list[Destination] = Field(min_length=1)

    @property
    def failure_alerts(self) -> bool:
        return (
            self.notify_on_completion if self.notify_on_failure is None else self.notify_on_failure
        )

    @field_validator("notifiers")
    @classmethod
    def one_manual_command(cls, entries: list[Destination]) -> list[Destination]:
        if sum(isinstance(d, Command) and d.allow_manual for d in entries) > 1:
            raise ValueError("Choose at most one command for immediate alerts.")
        return entries


def load_config() -> Config | None:
    config = private_config("notifications", Config)
    return config if config and config.enabled else None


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


def subject(project: str | None, title: str) -> str:
    prefix = " ".join(project.split())[:48] + " · " if project else ""
    return prefix + " ".join(title.split())[:100]


def excerpt(text: str) -> str:
    return " ".join(text.split())[:240]


def batch_message(lines: list[str]) -> str:
    message = ""
    for index, line in enumerate(lines):
        if len(message) + len(line) > 950:
            return message + f"\n+{len(lines) - index} more"
        message += ("\n" if message else "") + line
    return message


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
    return f"{subject(details.get('project'), title)} · {state}", excerpt(summary) or state


@dataclass
class Watch:
    working: bool = False
    misses: int = 0
    previous: dict | None = None
    pending: dict | None = None
    attempts: int = 0
    notified: str | None = None

    def observe(self, details: dict) -> None:
        replies = details.get("replies")
        if replies and replies[-1].get("source") != "terminal":
            latest = replies[-1]
            if (
                self.previous is not None
                and latest != self.previous
                and not details.get("delivery")
            ):
                self.working = True
            self.previous = latest
        elif self.previous is None:
            self.previous = {}
        if details.get("one_shot") or (
            details["state"] == "working" and details.get("delivery") in (None, "delivered", "read")
        ):
            self.working = True


class Notifications:
    def __init__(self, backend: Sessions, config: Config):
        self.backend = backend
        self.config = config
        self.manual = next(
            (d for d in config.notifiers if isinstance(d, Command) and d.allow_manual), None
        )
        self.watches: dict[tuple[str, str | None], Watch] = {}
        self.started: dict[str, float] = {}
        self.needs_input: set[str] = set()
        self.permission_check: Callable[[], set[str]] | None = None
        self.attention_check: Callable[[set[str]], None] | None = None
        self.record: Callable[[str, str, str, str], None] | None = None
        self.next_check = 0.0
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def notify_user(
        self, message: str, title: str, *, project: str | None = None, session_id: str | None = None
    ) -> dict[str, bool]:
        if not self.manual or self.stopped.is_set():
            raise ValueError("Immediate notifications are unavailable.")
        validate_prompt(message)
        if not title.strip() or not title.isprintable():
            raise ValueError("Provide a short, single-line title.")
        try:
            send(self.manual, subject(project, title), message)
        except (
            OSError,
            subprocess.SubprocessError,
            ValueError,
            TypeError,
            LookupError,
            AttributeError,
        ):
            # Command errors can include arguments and private notification text.
            print(f"{timestamp()} notify_user failed", file=sys.stderr, flush=True)
            raise ValueError("Notification command failed or timed out.") from None
        if session_id:
            self.remember_alert(session_id, message)
        print(f"{timestamp()} notify_user completed", file=sys.stderr, flush=True)
        return {"command_completed": True}

    def remember_alert(self, session_id: str, message: str) -> None:
        # Limit deduplication to watches already armed for this session.
        with self.lock:
            for (sid, _), watch in self.watches.items():
                if sid == session_id:
                    watch.notified = excerpt(message)

    def remember_start(self, session_id: str) -> None:
        """Bridge the interval between a launch receipt and the client's watch request."""
        now = time.monotonic()
        with self.lock:
            self.started = {sid: at for sid, at in self.started.items() if now - at < 120}
            self.started[session_id] = now

    def watch(self, session_id: str, message_id: str | None) -> dict:
        key = (session_id, message_id.lower() if message_id else None)
        details = self.backend.read(session_id, 1, False, message_id)
        with self.lock:
            if self.stopped.is_set():
                raise ValueError("Notifications are shutting down.")
            watch = self.watches.setdefault(key, Watch())
            if not message_id and session_id in self.started:
                watch.working |= time.monotonic() - self.started.pop(session_id) < 120
            watch.observe(details)
        return {
            "session_id": session_id,
            "message_id": message_id,
            "watching": True,
            "notification_hint": "User alert armed until server shutdown. No automatic client "
            "notification. " + FOLLOW_THROUGH,
        }

    def run(self) -> None:
        while not self.stopped.wait(3):
            try:
                self.check()
            except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
                print("Notification check failed. Will retry.", file=sys.stderr)

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=2)

    def check(self) -> None:
        permissions = self.permission_check() if self.permission_check else set()
        with self.lock:
            pending = self.watches.copy()
        sent = set()
        for key, watch in pending.items():
            if self.stopped.is_set():
                return
            session_id, message_id = key
            if session_id in permissions:
                continue
            if watch.pending is not None:
                self.finish(key, watch, sent)
                continue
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
            if not answered and state == "interrupted":
                with self.lock:
                    self.watches.pop(key, None)
                continue
            watch.pending = details
            self.finish(key, watch, sent)
        if self.config.notify_on_input and not self.stopped.is_set():
            sessions, warnings = self.backend.list_sessions(False)
            current = {s["id"] for s in sessions if s["state"] == "needs_input"}
            for session_id in current - self.needs_input - sent - permissions:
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
        if (
            self.attention_check
            and not self.stopped.is_set()
            and time.monotonic() >= self.next_check
        ):
            active = (
                self.config.failure_alerts
                or self.config.notify_on_attention
                or self.config.notify_on_delivery
                or self.config.auto_wake
            )
            self.next_check = time.monotonic() + (3 if active else 30)
            self.attention_check(sent)

    def finish(self, key: tuple[str, str | None], watch: Watch, sent: set[str]) -> None:
        # Retry the exact result even if the session disappears or starts a new turn.
        assert watch.pending is not None
        sent.add(key[0])
        watch.attempts += 1
        details = watch.pending
        duplicate = (
            details["state"] not in ("failed", "needs_input")
            and details.get("delivery") != "failed"
            and watch.notified == alert(details)[1]
        )
        if duplicate or self.deliver(details) or watch.attempts >= 3:
            with self.lock:
                self.watches.pop(key, None)

    def deliver(self, details: dict) -> bool:
        title, message = alert(details)
        if not self.broadcast(title, message):
            return False
        if details.get("id"):
            self.remember_alert(details["id"], message)
        if self.record and details.get("project"):
            self.record(details["project"], details["id"], "notification", message)
        return True

    def broadcast(self, title: str, message: str) -> bool:
        delivered = False
        for destination in self.config.notifiers:
            if self.stopped.is_set():
                break
            try:
                send(destination, title, message)
                delivered = True
            except (
                OSError,
                HTTPException,
                subprocess.SubprocessError,
                ValueError,
                TypeError,
                LookupError,
                AttributeError,
            ):
                # Provider exceptions can contain credentials, command arguments or session text.
                print(f"Notification failed ({destination.type}).", file=sys.stderr)
        return delivered

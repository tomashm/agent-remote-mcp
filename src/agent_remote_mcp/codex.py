"""Read and control only threads already loaded in the local Codex app server."""

import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from itertools import count
from pathlib import Path
from time import monotonic

from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection, unix_connect

from .backend import DeliveryUnconfirmed, Live, State, timestamp, uuid
from .local import run


def socket_path() -> Path:
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    return home / "app-server-control/app-server-control.sock"


class Client:
    def __init__(self, connection: ClientConnection):
        self.connection = connection
        self.ids = count(1)
        self.deadline = monotonic() + 5
        self.call("initialize", clientInfo={"name": "agent-remote", "version": "0.1.0"})
        connection.send(json.dumps({"method": "initialized"}))

    def call(self, method: str, **params: object) -> dict:
        request_id = next(self.ids)
        self.connection.send(json.dumps({"id": request_id, "method": method, "params": params}))
        while (remaining := self.deadline - monotonic()) > 0:
            response = json.loads(self.connection.recv(timeout=remaining))
            if response.get("id") == request_id and "method" not in response:
                if not isinstance(response.get("result"), dict):
                    raise ValueError(f"Codex rejected {method}. Check the thread locally.")
                return response["result"]
        raise ValueError("Codex timed out. Check the thread before retrying.")


@contextmanager
def connect() -> Generator[Client]:
    try:
        with unix_connect(
            socket_path(), open_timeout=2, close_timeout=1, max_size=16 * 1024 * 1024
        ) as connection:
            yield Client(connection)
    except (OSError, WebSocketException, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        raise ValueError(
            "Cannot reach the local Codex app server. Check the thread locally."
        ) from None


def state(status: dict) -> State:
    if status["type"] == "active":
        return "needs_input" if status.get("activeFlags") else "working"
    if status["type"] == "idle":
        return "idle"
    return "unknown"


def discover() -> list[Live]:
    if not socket_path().is_socket():
        return []
    sessions = []
    with connect() as client:
        cursor = None
        while True:
            page = client.call("thread/loaded/list", limit=100, cursor=cursor)
            for raw in page["data"]:
                uid = uuid(raw)
                if not uid:
                    continue
                try:
                    thread = client.call("thread/read", threadId=uid)["thread"]
                except ValueError:
                    # It can unload between the two requests.
                    continue
                if thread["id"] != uid or thread.get("parentThreadId"):
                    continue
                cwd = Path(thread["cwd"])
                if not cwd.is_absolute() or thread["status"]["type"] == "notLoaded":
                    continue
                sessions.append(
                    Live(
                        "codex",
                        uid,
                        cwd.resolve(),
                        thread.get("name") or "Codex",
                        state(thread["status"]),
                        timestamp(thread["updatedAt"]),
                        loaded=True,
                    )
                )
            cursor = page.get("nextCursor")
            if not cursor:
                return sessions


def replies(session: Live, count: int, chars: int) -> list[dict]:
    with connect() as client:
        turns = client.call(
            "thread/turns/list", threadId=session.uid, limit=count + 1, itemsView="summary"
        )["data"]
    results = []
    for turn in reversed(turns):
        for item in turn["items"]:
            if item["type"] == "agentMessage" and (text := item.get("text")):
                results.append({"text": text[:chars], "truncated": len(text) > chars})
    return results[-count:]


def message(session: Live, text: str) -> dict:
    # Pin the same local daemon. Never let a failed enqueue trigger a second delivery.
    run(
        "codex",
        "queue",
        "--remote",
        f"unix://{socket_path()}",
        "--thread",
        session.uid,
        f"--message={text}",
        cwd=session.cwd,
    )
    return {
        "session_id": session.id,
        "delivery": "queued",
        "delivery_note": "Queued in Codex. Delivery is unconfirmed. Check the next reply before resending.",
    }


def steer(session: Live, text: str) -> str:
    """Pin the active turn. A concurrent stop must never turn this into a new task."""
    with connect() as client:
        turns = client.call(
            "thread/turns/list", threadId=session.uid, limit=1, itemsView="notLoaded"
        )["data"]
        thread = client.call("thread/read", threadId=session.uid)["thread"]
        if (
            thread["id"] != session.uid
            or Path(thread["cwd"]).resolve() != session.cwd
            or state(thread["status"]) != "working"
            or thread["status"].get("activeFlags") != []
            or not turns
            or turns[0]["status"] != "inProgress"
            or not (turn := turns[0].get("id"))
        ):
            client.connection.close()
            raise ValueError("No unblocked Codex turn to steer.")
        try:
            reply = client.call(
                "turn/steer",
                threadId=session.uid,
                expectedTurnId=turn,
                input=[{"type": "text", "text": text}],
            )
        except (ValueError, OSError, WebSocketException) as exc:
            raise DeliveryUnconfirmed from exc
    if reply.get("turnId") != turn:
        raise DeliveryUnconfirmed
    return turn


def interrupt(session: Live) -> dict:
    with connect() as client:
        turns = client.call(
            "thread/turns/list", threadId=session.uid, limit=1, itemsView="notLoaded"
        )["data"]
        if not turns or turns[0]["status"] != "inProgress":
            raise ValueError("Codex has no active turn to interrupt.")
        client.call("turn/interrupt", threadId=session.uid, turnId=turns[0]["id"])
    return {"session_id": session.id, "interrupt_requested": True}

"""Run individual turns with each CLI's headless protocol and resume by exact ID."""

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_hex
from typing import IO

from .backend import Agent, NotIdle, State, timestamp
from .projects import get_project
from .rules import original_task

INSPECTION_TIMEOUT = 60
OBSERVATIONS = {
    "IDLE": "The agent appears idle. Check the original receipt before retrying.",
    "WORKING": "The agent appears busy. Wait for a reply.",
    "DRAFT": "There is a possible draft. Preserve it and ask the user.",
    "MENU": "The user must choose a menu option.",
    "APPROVAL": "A local approval is required. Leave it for the user.",
    "LOGIN": "The user must sign in locally.",
    "NEEDS_INPUT": "The agent needs input. Check what_needs_me.",
}


def invocation(
    agent: Agent, conversation: str | None, text: str, extra_args: tuple[str, ...] = ()
) -> tuple[list[str], bytes]:
    if agent == "claude":
        resume = ["--resume", conversation] if conversation else []
        return ["claude", "-p", "--output-format", "json", *extra_args, *resume], text.encode()
    if agent == "codex":
        resume = ["resume", conversation] if conversation else []
        return ["codex", "exec", "--json", *extra_args, *resume, "-"], text.encode()
    resume = ["--conversation", conversation] if conversation else []
    prompt = json.dumps({"event": "user", "message": {"content": text}}) + "\n"
    return [
        "agy",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        *extra_args,
        *resume,
    ], prompt.encode()


def result(agent: Agent, stream: IO[bytes]) -> tuple[str, str]:
    """Keep final agent text and the provider's conversation ID. Discard tool events."""
    conversation = answer = None
    if agent == "claude":
        data = json.load(stream)
        # Claude's verbose JSON includes the full event list, including tool output.
        if isinstance(data, list):
            data = next(
                (e for e in reversed(data) if isinstance(e, dict) and e.get("type") == "result"),
                None,
            )
        if isinstance(data, dict) and not data.get("is_error"):
            conversation, answer = data.get("session_id"), data.get("result")
    else:
        for line in stream:
            event = json.loads(line)
            if agent == "agy":
                if event.get("event") == "result":
                    data = event["result"]
                    if data.get("status") != "SUCCESS":
                        raise ValueError("Unsuccessful agy turn.")
                    conversation, answer = data.get("conversation_id"), data.get("response")
            elif event.get("type") == "thread.started":
                conversation = event.get("thread_id")
            elif event.get("type") == "item.completed":
                item = event["item"]
                if item.get("type") == "agent_message":
                    answer = item.get("text")
            elif event.get("type") == "turn.failed":
                raise ValueError("Unsuccessful Codex turn.")
    if not isinstance(conversation, str) or not re.fullmatch(
        r"[a-zA-Z0-9][\w-]{0,127}", conversation
    ):
        raise ValueError("Missing conversation ID.")
    if not isinstance(answer, str):
        raise TypeError("Missing agent response.")
    return conversation, answer


@dataclass
class Inspection:
    task: str
    remaining: deque[Agent]
    attempts: list[str] = field(default_factory=list)


@dataclass
class Job:
    agent: Agent
    root: Path
    title: str
    id: str = field(default_factory=lambda: token_hex(6))
    conversation: str | None = None
    state: State = "working"
    updated: str = field(default_factory=timestamp)
    replies: deque[dict] = field(default_factory=lambda: deque(maxlen=5))
    dialogue: deque[dict] = field(default_factory=lambda: deque(maxlen=12))
    process: subprocess.Popen[bytes] | None = None
    error: str | None = None
    one_shot: bool = False
    finished_at: float | None = None
    inspection: Inspection | None = None

    def summary(self) -> dict:
        row = {
            "id": self.id,
            "agent": self.agent,
            "title": self.title,
            "project": self.root.name,
            "state": self.state,
            "updated": self.updated,
            "directory": ".",
            "workspace": None,
            "one_shot": self.one_shot,
            "can_send": not self.one_shot
            and self.process is None
            and self.conversation is not None,
            "can_interrupt": self.process is not None,
            "has_screen": False,
        }
        if self.error:
            row["error"] = self.error
        if self.inspection:
            row["helper_attempts"] = list(self.inspection.attempts)
        return row


def stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    except ProcessLookupError:
        pass


class Direct:
    """Only resume conversations started in this process."""

    def __init__(self, roots: dict[str, Path]):
        self.roots = roots
        self.spawn_args: dict[Agent, tuple[str, ...]] = {}
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.closed = False
        self.context_projects: set[str] = set()
        self.one_shot_minutes = 60
        self.idle_minutes: int | None = None

    def _expire(self) -> None:
        """Drop only finished in-memory handles. Call with the job lock held."""
        now = time.monotonic()
        for sid, job in list(self.jobs.items()):
            minutes = self.one_shot_minutes if job.one_shot else self.idle_minutes
            if (
                minutes
                and job.process is None
                and job.finished_at is not None
                and now - job.finished_at >= 60 * minutes
            ):
                del self.jobs[sid]

    def _find(self, session_id: str) -> Job:
        self._expire()
        if session_id not in self.jobs:
            raise ValueError("No session with this ID in the current Agent Remote MCP process.")
        return self.jobs[session_id]

    def list_sessions(self, previews: bool) -> list[dict]:
        with self.lock:
            self._expire()
            rows = []
            for job in sorted(self.jobs.values(), key=lambda j: j.updated, reverse=True):
                row = job.summary()
                if previews and job.replies:
                    last = job.replies[-1]
                    row["latest"] = {
                        **last,
                        "text": last["text"][:220],
                        "truncated": last["truncated"] or len(last["text"]) > 220,
                    }
                rows.append(row)
            return rows

    def read(self, session_id: str, count: int, screen: bool, message_id: str | None) -> dict:
        del screen  # Background jobs have no terminal.
        if message_id:
            raise ValueError("Use a message_id only when send_message returned one.")
        with self.lock:
            job = self._find(session_id)
            return {**job.summary(), "replies": list(job.replies)[-count:], "screen": None}

    def conversations(self, root: Path, session_id: str | None) -> dict[str, list[dict]]:
        with self.lock:
            self._expire()
            return {
                sid: list(job.dialogue)
                for sid, job in self.jobs.items()
                if job.root == root and (session_id is None or sid == session_id)
            }

    def _remember(self, job: Job, role: str, text: str) -> None:
        if job.root.name in self.context_projects:
            offset = job.dialogue[-1]["offset"] + 1 if job.dialogue else 1
            job.dialogue.append(
                {
                    "role": role,
                    "text": text[:3000],
                    "truncated": len(text) > 3000,
                    "offset": offset,
                    "at": job.updated,
                }
            )

    def _start(self, job: Job, text: str) -> None:
        # Automatic inspection never inherits custom spawn flags or permission overrides.
        flags = () if job.inspection else self.spawn_args.get(job.agent, ())
        args, payload = invocation(job.agent, job.conversation, text, flags)
        if job.inspection:
            executable = shutil.which(job.agent)
            if not executable or not os.path.isabs(executable):
                raise ValueError("No installed helper.")
            args[0] = executable
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GIT_", "CMUX_", "HERDR_", "TUNNEL_"))
            and k not in {"CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID"}
        }
        env["AGENT_REMOTE_MANAGED"] = "1"
        env["AGENT_REMOTE_SESSION_ID"] = job.id
        try:
            process = subprocess.Popen(
                args,
                cwd=get_project(self.roots, job.root.name),
                env=env,
                start_new_session=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise ValueError(f"Cannot start {job.agent}. Check the CLI and project.") from None
        job.process = process
        job.finished_at = None
        job.state = "working"
        job.error = None
        job.updated = timestamp()
        if not job.inspection:
            self._remember(job, "user", text if job.conversation else original_task(text))
        threading.Thread(target=self._finish, args=(job, process, payload), daemon=True).start()

    def _finish(self, job: Job, process: subprocess.Popen[bytes], payload: bytes) -> None:
        assert process.stdin and process.stdout
        response = None
        timer = (
            threading.Timer(INSPECTION_TIMEOUT, stop, args=(process,)) if job.inspection else None
        )
        if timer:
            timer.start()
        try:
            with process.stdin:
                process.stdin.write(payload)
            response = result(job.agent, process.stdout)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            # Closing a broken protocol stream lets the CLI exit without logging private output.
            pass
        finally:
            process.stdout.close()
            code = process.wait()
            if timer:
                timer.cancel()
        with self.lock:
            if job.process is not process:
                return
            job.process = None
            job.finished_at = time.monotonic()
            job.updated = timestamp()
            if job.inspection:
                observation = (
                    OBSERVATIONS.get(response[1].strip().upper()) if response and not code else None
                )
                if not observation:
                    job.inspection.attempts[-1] = f"{job.agent} unavailable"
                    if not self._next_helper(job):
                        job.state = "failed"
                        job.error = (
                            "No helper could verify the screen. Check the original session locally."
                        )
                    return
                job.inspection.attempts[-1] = f"{job.agent} reported"
                job.replies.append({"time": job.updated, "text": observation, "truncated": False})
                job.state = "idle"
                return
            if code or response is None:
                job.state = "failed"
                job.error = f"{job.agent} returned no usable result (exit {code}). Check login, permissions and project trust."
            elif job.conversation and response[0] != job.conversation:
                job.state = "failed"
                job.error = (
                    "The CLI returned a different conversation ID. Check the session locally."
                )
            else:
                job.conversation, answer = response
                self._remember(job, "assistant", answer)
                job.replies.append(
                    {"time": job.updated, "text": answer[:3000], "truncated": len(answer) > 3000}
                )
                job.state = "idle"

    def _next_helper(self, job: Job) -> bool:
        """Try one CLI at a time under the job lock. Keep the same ID across failures."""
        check = job.inspection
        assert check is not None
        while check.remaining and not self.closed:
            job.agent = check.remaining.popleft()
            try:
                self._start(job, check.task)
            except ValueError:
                check.attempts.append(f"{job.agent} unavailable")
                continue
            check.attempts.append(f"{job.agent} started")
            return True
        return False

    def inspect_screen(self, root: Path, order: tuple[Agent, ...], task: str) -> dict:
        task += (
            " Reply with exactly one status word from " + ", ".join(OBSERVATIONS) + ". "
            "If you cannot verify this screen or lack read access, reply UNAVAILABLE."
        )
        check = Inspection(task, deque(order))
        with self.lock:
            self._expire()
            job = Job(order[0], root, "Screen inspection", one_shot=True, inspection=check)
            if not self._next_helper(job):
                return {"attempts": check.attempts}
            self.jobs[job.id] = job
            return {"attempts": list(check.attempts), "id": job.id}

    def spawn(self, root: Path, agent: Agent, task: str, *, one_shot: bool = False) -> dict:
        with self.lock:
            if self.closed:
                raise ValueError("The server is shutting down.")
            self._expire()
            job = Job(agent, root, " ".join(original_task(task).split())[:80], one_shot=one_shot)
            self._start(job, task)
            self.jobs[job.id] = job
            return {**job.summary(), "launch_id": job.id}

    def send(self, session_id: str, text: str) -> dict:
        with self.lock:
            job = self._find(session_id)
            if job.process:
                raise NotIdle("This agent is still working. Wait or interrupt its current turn.")
            if job.one_shot:
                raise ValueError("A one-shot agent cannot be resumed. Read its report instead.")
            if not job.conversation:
                raise ValueError("No completed turn to resume. Start a new session.")
            self._start(job, text)
            return {"session_id": job.id, "delivery": "submitted", "_started": job.summary()}

    def interrupt(self, session_id: str) -> dict:
        with self.lock:
            job = self._find(session_id)
            if job.process is None or job.process.poll() is not None:
                raise ValueError("This agent has no running turn.")
            stop(job.process)
            job.process = None
            job.finished_at = time.monotonic()
            job.state = "interrupted"
            job.updated = timestamp()
            return {"session_id": job.id, "interrupt_requested": True}

    def close(self) -> None:
        with self.lock:
            self.closed = True
            for job in self.jobs.values():
                if job.process:
                    stop(job.process)
            self.jobs.clear()

    def owns(self, session_id: str) -> bool:
        with self.lock:
            self._expire()
            return session_id in self.jobs

    def identities(self) -> tuple[set[int], set[tuple[Agent, str]]]:
        with self.lock:
            self._expire()
            return (
                {job.process.pid for job in self.jobs.values() if job.process},
                {(job.agent, job.conversation) for job in self.jobs.values() if job.conversation},
            )

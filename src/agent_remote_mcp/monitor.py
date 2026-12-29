"""Background transitions and bounded recovery shared by overlapping server processes."""

import sqlite3
import time
from pathlib import Path

from .decisions import Decisions, database
from .notifications import batch_message, subject


def receipt(
    inbox: Decisions, db: sqlite3.Connection, root: str, sid: str, original: str, state: str
) -> None:
    inbox.event(
        db,
        root,
        sid,
        state,
        f"Message {state}",
        message_id=original[:8],
    )


def observe(inbox: Decisions, states: dict[tuple[str, str], str], sent: set[str]) -> None:
    """Only a previously observed turn can finish. An absent or unknown session is inconclusive."""
    now = time.time()
    with database() as db:
        db.execute("DELETE FROM working WHERE seen < ?", (now - 86400,))
        for (root, sid), state in states.items():
            if state == "working":
                db.execute("INSERT OR REPLACE INTO working VALUES (?,?,?)", (root, sid, now))
            elif state in ("idle", "failed", "interrupted", "needs_input"):
                finished = db.execute(
                    "DELETE FROM working WHERE root=? AND session=?", (root, sid)
                ).rowcount
                if finished and state in ("idle", "failed"):
                    kind = "completed" if state == "idle" else "failed"
                    inbox.event(
                        db,
                        root,
                        sid,
                        kind,
                        "Turn " + kind,
                        push=bool(
                            kind == "failed"
                            and sid not in sent
                            and inbox.notifications
                            and inbox.notifications.config.failure_alerts
                        ),
                    )


def overdue(inbox: Decisions, item: dict) -> None:
    """Track a missed handoff once, independently of any retrying push notification."""
    root = str(inbox.backend.roots[item["project"]])
    with database() as db:
        if db.execute(
            "INSERT OR IGNORE INTO attention_alerts VALUES(?,?,?)",
            (root, "overdue:" + item["id"], time.time()),
        ).rowcount:
            inbox.event(
                db,
                root,
                item["session_id"] or "launch:" + item["id"],
                "delivery",
                f"{item['kind']} delivery {item['status']}",
            )


def reserve_wake(row: sqlite3.Row) -> bool:
    """One nudge per terminal at a time. Keep the retry budget across restarts."""
    now = time.time()
    if not 15 <= now - row["created"] <= 86400:
        return False
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM attention_alerts WHERE sent<?", (now - 7 * 86400,))
        if not db.execute("SELECT 1 FROM followups WHERE id=?", (row["id"],)).fetchone():
            return False
        root = row["root"]
        throttle = "terminal:" + row["target"]
        if db.execute(
            "SELECT 1 FROM attention_alerts WHERE root=? AND item=? AND sent>?",
            (root, throttle, now - 45),
        ).fetchone():
            return False
        for attempt in (1, 2):
            if db.execute(
                "INSERT OR IGNORE INTO attention_alerts VALUES(?,?,?)",
                (root, f"wake:{attempt}:" + row["id"], now),
            ).rowcount:
                db.execute(
                    "INSERT OR REPLACE INTO attention_alerts VALUES(?,?,?)", (root, throttle, now)
                )
                return True
    return False


def flush(inbox: Decisions, titles: dict[tuple[str, str], str]) -> None:
    """Claim pushes before external I/O. Retry a failed batch without repeating agent actions."""
    alerts = inbox.notifications
    if not alerts or alerts.stopped.is_set():
        return
    now = time.time()
    batch = []
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute(
            "SELECT * FROM events WHERE push_after<=? AND created>? ORDER BY seq",
            (now, now - 86400),
        ):
            if not inbox.allowed(row):
                continue
            # A previous server version may have queued a success for retry.
            if row["kind"] != "failed" or not alerts.config.failure_alerts:
                db.execute("UPDATE events SET push_after=NULL WHERE seq=?", (row["seq"],))
                continue
            batch.append(row)
            if len(batch) == 10:
                break
        db.executemany(
            "UPDATE events SET push_after=? WHERE seq=?", [(now + 60, r["seq"]) for r in batch]
        )
    if not batch:
        return
    lines = []
    for row in batch:
        title = titles.get((row["root"], row["session"])) or "Agent"
        lines.append(subject(Path(row["root"]).name, title) + " · Turn failed")
    if alerts.broadcast("Agent failed", batch_message(lines)):
        with database() as db:
            db.executemany(
                "UPDATE events SET push_after=NULL WHERE seq=?", [(r["seq"],) for r in batch]
            )

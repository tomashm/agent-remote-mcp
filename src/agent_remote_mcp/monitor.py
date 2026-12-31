"""Background transitions and bounded recovery shared by overlapping server processes."""

import sqlite3
import time
from pathlib import Path

from .decisions import ACK_TIMEOUT, Decisions, database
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


def reconcile(
    inbox: Decisions, roots: set[str], states: dict[tuple[str, str], str], started: float
) -> None:
    """Resolve stale reminders only from a fresh, positive observation or a receipt."""
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        launches = db.execute(
            """SELECT l.id,l.root,l.session FROM followups f JOIN launches l USING(id,root)
            WHERE f.session IS NULL AND f.created<? AND l.status='confirmed'
            AND l.submitted='submitted' AND l.session IS NOT NULL""",
            (started,),
        ).fetchall()
        for launch in launches:
            key = launch["root"], launch["session"]
            if key[0] in roots and states.get(key) in ("idle", "working"):
                db.execute("DELETE FROM followups WHERE id=?", (launch["id"],))
                inbox.event(db, *key, "chief_clear", "Launch confirmed")
        rows = db.execute(
            """SELECT root,session,kind,created FROM last_attention
            WHERE kind IN ('input','decision','delivery') AND created<?""",
            (started,),
        ).fetchall()
        for row in rows:
            key = row["root"], row["session"]
            if row["root"] not in roots or states.get(key) not in ("idle", "working"):
                continue
            if db.execute(
                """SELECT 1 FROM decisions WHERE root=? AND session=? AND acknowledged IS NULL
                UNION ALL SELECT 1 FROM permissions WHERE root=? AND session=? AND closed IS NULL
                UNION ALL SELECT 1 FROM followups WHERE root=? AND session=?""",
                key * 3,
            ).fetchone():
                continue
            if (
                row["kind"] != "input"
                and not db.execute(
                    "SELECT 1 FROM decisions WHERE root=? AND session=? AND acknowledged>=?",
                    (*key, row["created"]),
                ).fetchone()
            ):
                continue
            db.execute("UPDATE last_attention SET blocked=0 WHERE root=? AND session=?", key)
            db.execute(
                "DELETE FROM attention_alerts WHERE root=? AND item=?", (key[0], "input:" + key[1])
            )
            inbox.event(db, *key, "chief_clear", "Previous blocker resolved")


def reserve_wake(
    uid: str,
    root: str,
    sid: str,
    target: str,
    *,
    chief: Decisions | None = None,
    resume: bool = False,
) -> bool:
    """Claim before sending. One pickup reminder or two queue nudges per original item."""
    now = time.time()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM attention_alerts WHERE sent<?", (now - 7 * 86400,))
        if db.execute(
            """SELECT 1 FROM launches l JOIN deadlines d USING(mission)
            WHERE l.root=? AND l.session=? AND d.due<=?""",
            (root, sid, now),
        ).fetchone():
            return False
        if resume:
            if (
                not chief
                or not db.execute(
                    """SELECT 1 FROM decisions WHERE id=? AND root=? AND session=?
                AND answer IS NOT NULL AND answered BETWEEN ? AND ?
                AND delivered IS NULL AND acknowledged IS NULL""",
                    (uid, root, sid, now - 86400, now - ACK_TIMEOUT),
                ).fetchone()
            ):
                return False
        elif not db.execute(
            """SELECT 1 FROM followups WHERE id=? AND root=? AND session=? AND target=?
            AND created BETWEEN ? AND ?""",
            (uid, root, sid, target, now - 86400, now - 15),
        ).fetchone():
            return False
        throttle = "terminal:" + target
        if db.execute(
            "SELECT 1 FROM attention_alerts WHERE root=? AND item=? AND sent>?",
            (root, throttle, now - 45),
        ).fetchone():
            return False
        for attempt in (1,) if resume else (1, 2):
            if db.execute(
                "INSERT OR IGNORE INTO attention_alerts VALUES(?,?,?)",
                (root, f"wake:{attempt}:" + uid, now),
            ).rowcount:
                db.execute(
                    "INSERT OR REPLACE INTO attention_alerts VALUES(?,?,?)", (root, throttle, now)
                )
                if chief:
                    kind = "chief_resume" if resume else "chief_wake"
                    chief.event(
                        db, root, sid, kind, "Pickup reminder" if resume else "Inbox wake-up"
                    )
                return True
    return False


def recent_wakes() -> set[tuple[str, str]]:
    """Give an agent one receipt interval to respond before escalating."""
    with database() as db:
        return {
            (row["root"], row["item"].split(":")[-1])
            for row in db.execute(
                "SELECT root,item FROM attention_alerts WHERE item LIKE 'wake:%' AND sent>?",
                (time.time() - ACK_TIMEOUT,),
            )
        }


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

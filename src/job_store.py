"""Durable records for long work, so a job is never only a running task.

A sweep or a triage used to be a turn: it lived in `running_turns`, it owned
the conversation's reply slot while it ran, and a deploy ended it with
nothing written down. This table is the other half of fixing that — the
part that survives the machine going away.

It lives in the same sqlite file as the conversation so a job and the
message that started it commit together.

Durability here means *resume after a restart*, not survive one: a Fly
deploy kills the machine. How much is salvaged depends on the job's cursor,
which is job-kind specific and may be absent, in which case the job can only
be re-run from the start or abandoned.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

log = logging.getLogger(__name__)

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
INTERRUPTED = "interrupted"

LIVE_STATUSES = (QUEUED, RUNNING)
MAX_ATTEMPTS = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT    NOT NULL,
    chat_id     INTEGER NOT NULL,
    thread_id   INTEGER NOT NULL DEFAULT 0,
    status      TEXT    NOT NULL,
    prompt      TEXT    NOT NULL,
    cursor      TEXT,
    progress    TEXT,
    result      TEXT,
    error       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  REAL    NOT NULL DEFAULT (strftime('%s','now')),
    updated_at  REAL    NOT NULL DEFAULT (strftime('%s','now')),
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_session ON jobs(chat_id, thread_id, status);
"""


def _row(r: sqlite3.Row) -> dict:
    return dict(r) if r is not None else None


class JobStore:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)

    # ---- creating ----

    def enqueue(self, kind: str, chat_id: int, thread_id: int, prompt: str) -> tuple[int, bool]:
        """Queue a job. Returns (id, created).

        One live job per kind per conversation: asking twice gives back the
        job already running rather than starting a second sweep over the same
        833 chats.
        """
        existing = self._conn.execute(
            "SELECT id FROM jobs WHERE kind = ? AND chat_id = ? AND thread_id = ? "
            f"AND status IN ({','.join('?' * len(LIVE_STATUSES))}) ORDER BY id LIMIT 1",
            (kind, chat_id, thread_id, *LIVE_STATUSES),
        ).fetchone()
        if existing is not None:
            return existing["id"], False
        cur = self._conn.execute(
            "INSERT INTO jobs (kind, chat_id, thread_id, status, prompt) "
            "VALUES (?, ?, ?, ?, ?)",
            (kind, chat_id, thread_id, QUEUED, prompt),
        )
        return cur.lastrowid, True

    # ---- running ----

    def claim(self, limit: int = 1) -> list[dict]:
        """Take up to `limit` queued jobs and mark them running."""
        claimed = []
        for row in self._conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY id LIMIT ?", (QUEUED, limit)
        ).fetchall():
            changed = self._conn.execute(
                "UPDATE jobs SET status = ?, attempts = attempts + 1, "
                "updated_at = strftime('%s','now') WHERE id = ? AND status = ?",
                (RUNNING, row["id"], QUEUED),
            ).rowcount
            if changed:
                claimed.append(_row(self.get(row["id"])))
        return claimed

    def set_progress(self, job_id: int, progress: str, cursor: str | None = None) -> None:
        if cursor is None:
            self._conn.execute(
                "UPDATE jobs SET progress = ?, updated_at = strftime('%s','now') WHERE id = ?",
                (progress, job_id),
            )
        else:
            self._conn.execute(
                "UPDATE jobs SET progress = ?, cursor = ?, "
                "updated_at = strftime('%s','now') WHERE id = ?",
                (progress, cursor, job_id),
            )

    def finish(self, job_id: int, result: str) -> None:
        self._settle(job_id, SUCCEEDED, result=result)

    def fail(self, job_id: int, error: str) -> None:
        self._settle(job_id, FAILED, error=error)

    def cancel(self, job_id: int) -> bool:
        """Cancel a job that has not settled. True if this call cancelled it."""
        changed = self._conn.execute(
            f"UPDATE jobs SET status = ?, finished_at = strftime('%s','now'), "
            f"updated_at = strftime('%s','now') WHERE id = ? "
            f"AND status IN ({','.join('?' * len(LIVE_STATUSES))})",
            (CANCELLED, job_id, *LIVE_STATUSES),
        ).rowcount
        return bool(changed)

    def _settle(self, job_id: int, status: str, result=None, error=None) -> None:
        self._conn.execute(
            "UPDATE jobs SET status = ?, result = ?, error = ?, "
            "finished_at = strftime('%s','now'), updated_at = strftime('%s','now') "
            "WHERE id = ?",
            (status, result, error, job_id),
        )

    # ---- restarts ----

    def reclaim_orphans(self) -> list[dict]:
        """On boot, nothing can still be running: the machine is new.

        Mark every `running` job `interrupted`, then re-queue the ones with
        attempts left. Returns the interrupted rows as they were, so the
        caller can report what was lost.
        """
        orphans = [
            _row(r)
            for r in self._conn.execute(
                "SELECT * FROM jobs WHERE status = ?", (RUNNING,)
            ).fetchall()
        ]
        if not orphans:
            return []
        self._conn.execute(
            "UPDATE jobs SET status = ?, updated_at = strftime('%s','now') "
            "WHERE status = ?",
            (INTERRUPTED, RUNNING),
        )
        for job in orphans:
            if job["attempts"] < MAX_ATTEMPTS:
                self._conn.execute(
                    "UPDATE jobs SET status = ?, updated_at = strftime('%s','now') "
                    "WHERE id = ?",
                    (QUEUED, job["id"]),
                )
            else:
                self._settle(
                    job["id"], FAILED,
                    error=f"gave up after {job['attempts']} attempts across restarts",
                )
        log.info("re-queued %d job(s) interrupted by a restart", len(orphans))
        return orphans

    # ---- reading ----

    def get(self, job_id: int):
        return self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def live(self, chat_id: int | None = None, thread_id: int | None = None) -> list[dict]:
        sql = (
            "SELECT * FROM jobs WHERE status IN "
            f"({','.join('?' * len(LIVE_STATUSES))})"
        )
        args: list = list(LIVE_STATUSES)
        if chat_id is not None:
            sql += " AND chat_id = ? AND thread_id = ?"
            args += [chat_id, thread_id or 0]
        return [_row(r) for r in self._conn.execute(sql + " ORDER BY id", args).fetchall()]

    def recent(self, limit: int = 10) -> list[dict]:
        return [
            _row(r)
            for r in self._conn.execute(
                "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]

    def describe(self, chat_id: int | None = None, thread_id: int | None = None) -> str:
        """A line per live job, for answering 'how's it going' from the table
        instead of interrupting the job to ask it."""
        rows = self.live(chat_id, thread_id)
        if not rows:
            return "No jobs running."
        out = []
        for row in rows:
            age = int(time.time() - row["created_at"])
            elapsed = f"{age // 60}m" if age >= 60 else f"{age}s"
            bits = [f"#{row['id']} {row['kind']} ({row['status']}, {elapsed})"]
            if row["progress"]:
                bits.append(row["progress"])
            out.append(" — ".join(bits))
        return "\n".join(out)

    def as_json(self, chat_id: int | None = None, thread_id: int | None = None) -> str:
        return json.dumps(self.live(chat_id, thread_id), indent=2)

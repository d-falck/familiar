"""Per-session message history in SQLite.

A session is a (chat_id, thread_id) pair. thread_id is the Telegram forum
topic id (message_thread_id); it's 0 for DMs and non-topic chats, so each
forum topic is an isolated conversation while normal chats are unaffected.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    thread_id  INTEGER NOT NULL DEFAULT 0,
    role       TEXT    NOT NULL,
    author     TEXT,
    content    TEXT    NOT NULL,
    created_at REAL    NOT NULL DEFAULT (strftime('%s','now'))
);
"""


class History:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_CREATE_TABLE)
        # Migrate pre-thread databases BEFORE building the thread-aware index.
        cols = [r[1] for r in self._conn.execute("PRAGMA table_info(messages)").fetchall()]
        if "thread_id" not in cols:
            self._conn.execute(
                "ALTER TABLE messages ADD COLUMN thread_id INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_session "
            "ON messages(chat_id, thread_id, id)"
        )

    def add_user(self, chat_id: int, author: str, text: str, *, thread_id: int = 0) -> None:
        self._conn.execute(
            "INSERT INTO messages (chat_id, thread_id, role, author, content) "
            "VALUES (?, ?, 'user', ?, ?)",
            (chat_id, thread_id, author, text),
        )

    def add_assistant(self, chat_id: int, text: str, *, thread_id: int = 0) -> None:
        self._conn.execute(
            "INSERT INTO messages (chat_id, thread_id, role, author, content) "
            "VALUES (?, ?, 'assistant', NULL, ?)",
            (chat_id, thread_id, text),
        )

    def has_assistant_prefix(
        self, chat_id: int, prefix: str, *, thread_id: int = 0, since: float = 0.0
    ) -> bool:
        """True if an assistant row in this session starting with ``prefix``
        was written at/after ``since`` (unix seconds). Used to make scheduled
        sends idempotent across retries and restarts."""
        row = self._conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND thread_id = ? "
            "AND role = 'assistant' AND created_at >= ? "
            "AND substr(content, 1, ?) = ? LIMIT 1",
            (chat_id, thread_id, since, len(prefix), prefix),
        ).fetchone()
        return row is not None

    def unanswered_sessions(self, since: float) -> list[tuple[int, int, float]]:
        """Sessions whose newest row is a user message written at/after
        ``since``, i.e. someone spoke and never got an answer.

        A restart lands here: the message is written to history on arrival but
        the reply only after the turn completes, so a deploy mid-turn leaves
        the question stored and unanswered. Telegram will not redeliver it —
        the poll offset has already moved past it — so nothing else will ever
        notice. Returns (chat_id, thread_id, created_at), oldest first.
        """
        rows = self._conn.execute(
            """
            SELECT m.chat_id, m.thread_id, m.role, m.created_at
            FROM messages m
            JOIN (
                SELECT chat_id, thread_id, MAX(id) AS last_id
                FROM messages GROUP BY chat_id, thread_id
            ) last
            ON m.id = last.last_id
            WHERE m.role = 'user' AND m.created_at >= ?
            ORDER BY m.created_at
            """,
            (since,),
        ).fetchall()
        return [(r[0], r[1], r[3]) for r in rows]

    def load_as_messages(self, chat_id: int, thread_id: int = 0) -> list[dict]:
        """Return one session as Anthropic-shaped turns, coalescing consecutive user rows."""
        rows = self._conn.execute(
            "SELECT role, author, content FROM messages "
            "WHERE chat_id = ? AND thread_id = ? ORDER BY id",
            (chat_id, thread_id),
        ).fetchall()

        messages: list[dict] = []
        pending: list[str] = []
        for role, author, content in rows:
            if role == "user":
                pending.append(f"{author}: {content}" if author else content)
                continue
            if pending:
                messages.append({"role": "user", "content": "\n".join(pending)})
                pending.clear()
            messages.append({"role": "assistant", "content": content})
        if pending:
            messages.append({"role": "user", "content": "\n".join(pending)})
        return messages

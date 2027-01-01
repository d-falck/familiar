"""Bounded local diagnostics for calendar reviews. No conversation or calendar content."""
import hashlib
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

log = logging.getLogger(__name__)
active = ContextVar("calendar_review", default=None)
LIMIT = 512 * 1024


@contextmanager
def review(state_path, key=None, message_id=None):
    """Correlate retries by opaque tags. The salt is local and never logged."""
    path = state_path.with_suffix(".audit.jsonl")
    secret = state_path.with_suffix(".audit.key")
    try:
        if not secret.exists():
            with os.fdopen(os.open(secret, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as handle:
                handle.write(os.urandom(32))
        salt = secret.read_bytes()
        if len(salt) != 32:
            raise ValueError("Invalid audit key")
        tags = {}
        for name, value in (("chat", key), ("activity", message_id)):
            if value is not None:
                tags[name] = hashlib.blake2b(str(value).encode(), key=salt, digest_size=12).hexdigest()
        token = active.set((path, tags))
    except (OSError, ValueError):
        log.warning("Calendar diagnostics unavailable")
        token = active.set(None)
    try:
        yield
    finally:
        active.reset(token)


def trace(stage, *, count=None, new=None, holds=None, editable=None, notices=None):
    """Accept only fixed stage codes and numeric counts, never payloads or errors."""
    context = active.get()
    if context is None:
        return
    path, tags = context
    row = dict(tags, at=datetime.now(timezone.utc).isoformat(), stage=stage)
    for name, value in (("count", count), ("new", new), ("holds", holds),
                        ("editable", editable), ("notices", notices)):
        if type(value) is int:
            row[name] = value
    try:
        if path.exists() and path.stat().st_size >= LIMIT:
            path.replace(path.with_suffix(".previous"))
        with os.fdopen(os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "a") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError:
        log.warning("Calendar diagnostics write failed")


def reject(stage):
    trace(stage)
    return False

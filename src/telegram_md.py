"""Shared Telegram MarkdownV2 sender with a safe plain-text fallback.

Used by every outbound path (the Telegram handler's replies, the scheduler's
proactive nudges, and the Composio/voice webhook posts) so they all render
markdown consistently and never silently drop a message.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import telegramify_markdown
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter

log = logging.getLogger("telegram_md")

# A ``send`` callable takes ``(body, parse_mode_or_None)`` and returns an
# awaitable. This lets the same logic serve send_message and reply_text.
Send = Callable[[str, object], Awaitable[object]]


async def send_markdown(send: Send, text: str) -> object | None:
    """Send every part in order, returning the last message on success."""
    last = None
    while text:
        end = min(3900, len(text))
        if end < len(text):
            end = text.rfind("\n", 0, end) + 1 or end
        raw, text = text[:end], text[end:]
        if raw.strip():
            try:
                last = await _send_part(send, raw)
            except RetryAfter as exc:
                # Telegram explicitly rejected this part. Retry only this part.
                await asyncio.sleep(exc.retry_after)
                try:
                    last = await _send_part(send, raw)
                except RetryAfter:
                    log.warning("Telegram still throttling reply after retry")
                    return None
            if last is None:
                break
    return last


async def _send_part(send: Send, raw: str) -> object | None:
    md = None
    try:
        # telegramify renders unordered lists with a ⦁ (Z-NOTATION SPOT) glyph
        # that looks broken in Telegram; swap it for a clean bullet.
        md = telegramify_markdown.markdownify(raw).replace("⦁", "•")
    except Exception:
        log.exception("markdownify failed; sending plain text")
    if md:
        try:
            return await send(md, ParseMode.MARKDOWN_V2)
        except RetryAfter:
            raise
        except BadRequest as exc:
            log.warning("MarkdownV2 rejected (%s); retrying as plain text", exc)
        except Exception:
            # A transport error can happen after Telegram accepted the request.
            # Retrying then creates two identical messages. Only BadRequest is
            # a definite rejection and therefore safe to retry as plain text.
            log.exception("markdown send failed with unknown delivery state; not retrying")
            return None
    try:
        return await send(raw, None)
    except RetryAfter:
        raise
    except Exception:
        log.exception("plain-text send failed")
        return None

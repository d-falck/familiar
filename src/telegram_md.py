"""Shared Telegram MarkdownV2 sender with a safe plain-text fallback.

Used by every outbound path (the Telegram handler's replies, the scheduler's
proactive nudges, and the Composio/voice webhook posts) so they all render
markdown consistently and never silently drop a message.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

import telegramify_markdown
from telegram.constants import ParseMode
from telegram.error import BadRequest

log = logging.getLogger("telegram_md")

# A ``send`` callable takes ``(body, parse_mode_or_None)`` and returns an
# awaitable. This lets the same logic serve send_message and reply_text.
Send = Callable[[str, object], Awaitable[object]]


async def send_markdown(send: Send, text: str) -> object | None:
    last = None
    while text:
        end = min(len(text), 3900)
        while len(text[:end].encode("utf-16-le")) > 7800:
            end = end * 3 // 4
        if end < len(text):
            end = text.rfind("\n", end // 2, end) + 1 or end
        last = await _part(send, text[:end])
        if last is None:
            break
        text = text[end:]
    return last


async def _part(send: Send, raw: str) -> object | None:
    md = None
    try:
        # telegramify renders unordered lists with a ⦁ (Z-NOTATION SPOT) glyph
        # that looks broken in Telegram; swap it for a clean bullet.
        md = telegramify_markdown.markdownify(raw).replace("⦁", "•")
    except Exception:
        log.exception("markdownify failed; sending plain text")
    if md and len(md.encode("utf-16-le")) <= 8192:
        try:
            return await send(md, ParseMode.MARKDOWN_V2)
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
    except Exception:
        log.exception("plain-text send failed")
        return None

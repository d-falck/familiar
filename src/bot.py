"""Telegram long-polling bot that forwards @mentions to Claude + Composio MCP."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from composio import Composio
from dotenv import load_dotenv
from telegram import MessageEntity, ReactionTypeEmoji, Update
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import codex_backend
import job_store
import context_window
import control_centre
import fast_path
import model_switch
from agent import consolidate_reply, respond
from feedback import Feedback, parse_callback, rated_keyboard, send_rated
from history import History
from refusal import (
    is_backend_error,
    is_limit_message,
    is_limit_reply,
    is_refusal,
    undeliverable_reason,
)
from silence import SILENCE_INSTRUCTION, is_placeholder_reply, is_silent
from telegram_md import send_markdown
from voice import transcribe as transcribe_voice
from webhook import build_app as build_webhook_app

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("bot")

# Sent on a direct user turn when the model collapses into a bare placeholder
# ("(no response)"/"<silent>"/empty) instead of a real answer. Never send the
# raw placeholder to the user — that's a bug, not a message.
EMPTY_REPLY_FALLBACK = (
    "⚠️ Sorry — that turn ended without producing a reply (usually a "
    "long/heavy task dropping its output). Nothing's lost on my end — re-send "
    "and I'll pick it straight back up."
)

_TRANSIENT_STREAM_ERRORS = (
    "separator is not found, and chunk exceed the limit",
    "the socket connection was closed unexpectedly",
)


def _contains_transient_stream_error(value: object) -> bool:
    """Detect provider/parser failures whether raised or returned as text."""
    detail = str(value).lower()
    return any(marker in detail for marker in _TRANSIENT_STREAM_ERRORS)


_OVERSIZED_MESSAGE_ERRORS = (
    "codex json event exceeded the stream buffer",
    "exceeded maximum buffer size",
    "exceeds limit",
)


# Provider usage/quota exhaustion is detected in `refusal.py` so that the
# proactive paths (scheduler, webhook) share one definition with this one.
# Distinct from every other failure mode: the turn is fine, the *model* is
# unavailable, and the fix is to switch models — which the agent itself cannot
# do for you, because it's the unavailable thing. So on a direct turn these get
# a pointer to the /model command, which runs without the agent.
def _model_switch_hint(current_model: str | None = None) -> str:
    """Point at the /model command, naming a model that ISN'T the one that
    just hit a limit."""
    alternative = model_switch.suggest_alternative(current_model)
    return (
        "\n\n⚙️ Looks like a model/quota limit. You can switch me without "
        f"needing me: send `/model {alternative}` (or `/model` to see every "
        "option, `/model reset` to go back to the default)."
    )


_is_limit_message = is_limit_message


# Interrupt-on-send used to treat EVERY new message as "scrap that and
# re-plan", which is right for a correction and wrong for anything else: a
# 62-minute triage was destroyed by the word "sup". Matching the safe phrases
# instead is a losing game — the allowlist cannot cover "yo", "?" or a brand
# new request, and anything it misses kills the job. So match the small,
# reliable set that really does mean stop, and let everything else wait.
_STOP_REQUEST = re.compile(
    r"^\s*(?:/stop|stop|cancel|abort|wait|hold on|hang on|no wait|"
    r"scrap that|forget it|never mind|nevermind|belay that)\b",
    re.IGNORECASE,
)

# Long work runs as a job, not as a turn: it never holds the conversation's
# reply slot, its state is on disk, and a restart picks it up again.
JOB_POLL_SECONDS = int(os.environ.get("JOB_POLL_SECONDS", "5"))
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "2"))
JOB_PREAMBLE = (
    "[background job #{id} — {kind}]\n"
    "You are running as a background job, not in the chat. Damon is not "
    "waiting on this message and can keep talking to you in the meantime. "
    "Record progress as you go with `/app/.venv/bin/python /app/src/job_cli.py "
    "progress --id {id} --text \"...\"` so he can ask how it is going "
    "without interrupting you. Your final message is what gets sent to him: "
    "make it the result, keep it short, and reply with the silence sentinel "
    "if there is genuinely nothing worth sending. For triage, keep the "
    "decision list in the report. In chat, explain the result and ask at "
    "most one question about one item, with enough context to answer it. "
    "Wait for Damon to answer before raising another decision. "
    "Before reporting calendar results, verify the current calendar and tracker and check "
    "the conversation for confirmations already sent. Report only fresh, verified outcomes. "
    "After a restart, check the job's saved progress and deployed revision before repeating work.\n\n"
)

@dataclass
class DirectTurn:
    """One delivery owner per session. Only unsteered inputs need another pass."""
    ids: list[int] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    steer: Callable[[str], Awaitable[bool]] | None = None
    draft: str = ""
    prior_inputs: list[str] = field(default_factory=list)


def _is_stop_request(text: str) -> bool:
    """True when the message means 'drop what you are doing'."""
    return bool(_STOP_REQUEST.match(text or ""))


def _user_error_message(exc: Exception, current_model: str | None = None) -> str:
    """Never leak low-level provider/HTTP parser errors into Telegram."""
    detail = str(exc).lower()
    if "chatgpt login required" in detail:
        return "ChatGPT sign-in is missing. Paid fallback is off. Use /model opus to restore chat while we reconnect."
    if _contains_transient_stream_error(exc):
        return (
            "That turn hit a temporary connection error. Please send it again; "
            "your previous data was not changed."
        )
    if _is_limit_message(exc):
        return (
            "That turn was blocked by a model usage/quota limit, not by "
            "anything you asked for." + _model_switch_hint(current_model)
        )
    if any(marker in detail for marker in _OVERSIZED_MESSAGE_ERRORS):
        # SDK buffer overflow on one huge tool_result (typically a full-res
        # image read). Say what actually happened instead of "internal error".
        return (
            "That turn pulled in a single result too large for my pipeline "
            "and got cut off. Some actions may have completed. I'll check "
            "what happened before retrying."
        )
    return "I hit an internal error on that turn. Please try again."


def _sanitize_direct_reply(reply: object) -> str:
    """Sanitize failures that a backend returned as normal assistant text."""
    text = str(reply or "")
    if _contains_transient_stream_error(text):
        return (
            "That turn hit a temporary connection error. Please send it again; "
            "your previous data was not changed."
        )
    return text

# Sent instead of the raw provider refusal string when a turn comes back as a
# usage-policy block. The refusal itself is never written to history: the whole
# transcript is replayed on every turn and the classifier reads all of it, so a
# stored refusal re-trips it forever and wedges the session (see refusal.py).
REFUSAL_FALLBACK = (
    "⚠️ That turn came back as a provider usage-policy block, not a real "
    "reply. I haven't saved it to this conversation, so it won't wedge the "
    "thread — try rephrasing, or start a fresh topic if it keeps happening."
)

# Shared guard for every proactive path that might say "X is waiting on you /
# want me to draft a reply". 30 Nov 2026: triage flagged Alex Haynes' Sunday
# email as unanswered and offered a draft, but Damon had replied 8 hours
# earlier ("i already replied didn't you see???"). The inbox label alone is
# not proof that the ball is in his court.
REPLY_CHECK = (
    "Before you flag any email as waiting on a reply from Damon, or offer to "
    "draft one, open the thread (GMAIL_FETCH_MESSAGE_BY_THREAD_ID) and read "
    "the newest message. If the newest message is FROM Damon (SENT label), or "
    "he has sent anything in the thread since the one you are about to "
    "flag, it is not waiting on him: say nothing about it. Search the Sent "
    "folder for the sender/subject if the thread view is unclear. If the "
    "check fails or is ambiguous, stay silent rather than guess. Same rule "
    "for calendar offers: query first, then speak."
)

# The once-daily morning nudge fired by the scheduler. Kept deliberately tight:
# Damon is overwhelmed and wants a short nudge, not a wall of text. Iterate on
# this over time.
TRIAGE_INSTRUCTION = (
    "Daily triage nudge — HIGH bar, silent-by-default. Most mornings there is "
    "nothing worth sending: when that's the case, respond with the silence "
    "sentinel and send nothing. Only break silence for a GENUINE same-day "
    "actionable with real cost: a hard deadline today, someone actively blocked "
    "on his reply, or a time-critical change. Keep it to a couple of lines. "
    "Do NOT surface: (a) anything already on his calendar or that recurs and he "
    "already knows about — housekeeper/cleaner days, scheduled meetings, "
    "rehearsals, deliveries, parcels; (b) a generic 'your most important task "
    "today is X' or task-list pointer — he can see his own task list; (c) "
    "newsletters, receipts, routine noise; (d) anything already flagged on a "
    "previous day. He has repeatedly called routine morning nudges noise, so "
    "when in doubt, stay silent.\n\n"
    f"{REPLY_CHECK}\n\n"
    f"{SILENCE_INSTRUCTION}"
)

# Hours and destinations live in jobs.py so the Notion control-centre page
# renders exactly what the scheduler runs.
from jobs import (  # noqa: E402
    CONTROL_CENTRE_HOUR,
    FINANCE_DIGEST_CHAT_ID,
    FINANCE_DIGEST_HOUR,
    FINANCE_EVENING_DIGEST_HOUR,
    FINANCE_DIGEST_RETRY_UNTIL_HOUR,
    FINANCE_DIGEST_SCRIPT,
    FINANCE_DIGEST_THREAD_ID,
    MACRO_PROMPT_CHAT_ID,
    MACRO_PROMPT_HOUR,
    MACRO_PROMPT_SCRIPT,
    MACRO_PROMPT_THREAD_ID,
    TRIAGE_HOUR,
)


def _format_macro_prompt(report: str) -> str:
    """Turn daily_prompt.py's diagnostic report into one short user prompt."""
    meals: list[str] = []
    already = re.search(
        r"ALREADY IN NOTION:\s*(\d+) item\(s\) \| "
        r"([\d.]+) kcal, ([\d.]+)P ([\d.]+)C ([\d.]+)F",
        report,
    )
    for line in report.splitlines():
        match = re.search(
            r"\[(?: NEW  |ROLLOVER)\]\s+(\w+)\s+\|\s+(.+?)\s+\|\s+"
            r"([\d.]+) kcal, ([\d.]+)P",
            line,
        )
        if match:
            meal, item, calories, protein = match.groups()
            meals.append(f"{meal.lower()} — {item} ({calories} kcal / {protein}P)")

    prefix = "Macro check-in."
    yesterday = re.search(r"^YESTERDAY IN NOTION: (\d+) item\(s\)$", report, re.MULTILINE)
    if already and int(already.group(1)):
        prefix = f"Already logged today: {already.group(2)} kcal / {already.group(3)}P."
    elif already and yesterday and int(yesterday.group(1)) == 0:
        prefix = "It’s been a couple of days since we logged food. Let’s pick up with today."
    if meals:
        return f"{prefix} Work meals: {'; '.join(meals)}. Did you eat all, most, some, or none of each? Anything else today?"
    return f"{prefix} Nothing pre-filled from work today. What did you eat?"


async def _send_daily_macro_prompt(telegram_bot, history) -> None:
    """Run the durable pre-fill and post it directly to the Macros topic.

    At most once per local day: a stamp file next to the script records the
    last day sent, so a restart, or moving MACRO_PROMPT_HOUR later on a day it
    already fired, can't post a second check-in."""
    from datetime import datetime

    today = datetime.now(ZoneInfo(os.environ.get("TIMEZONE", "UTC"))).date().isoformat()
    stamp = Path(MACRO_PROMPT_SCRIPT).with_name("last_prompt_date.txt")
    try:
        if stamp.read_text().strip() == today:
            return
    except OSError:
        pass
    proc = await asyncio.create_subprocess_exec(
        "/app/.venv/bin/python3",
        MACRO_PROMPT_SCRIPT,
        today,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode:
        raise RuntimeError(
            f"macro prompt script failed ({proc.returncode}): "
            f"{stderr.decode(errors='replace')[-1000:]}"
        )
    message = _format_macro_prompt(stdout.decode(errors="replace"))
    history.add_assistant(
        MACRO_PROMPT_CHAT_ID, message, thread_id=MACRO_PROMPT_THREAD_ID
    )
    await send_markdown(
        lambda body, pm: telegram_bot.send_message(
            chat_id=MACRO_PROMPT_CHAT_ID,
            message_thread_id=MACRO_PROMPT_THREAD_ID,
            text=body,
            parse_mode=pm,
        ),
        message,
    )
    try:
        stamp.write_text(today)
    except OSError:
        log.exception("could not write macro prompt stamp")


def _digest_header(report_date: str, *, so_far: bool = False) -> str:
    """First token of the digest script's output for ``report_date``, e.g.
    ``"Mon 9 Nov:"`` — the dedup key for already-sent digests. The evening
    "so far" run uses ``"Mon 9 Nov so far:"`` so it can never be mistaken for
    (and suppress) the next morning's final digest of the same day."""
    from datetime import date

    d = date.fromisoformat(report_date)
    return f"{d:%a} {d.day} {d:%b}{' so far' if so_far else ''}:"


def _evening_digest_date(now_dt):
    """The day the end-of-day digest covers. At 00:00 the clock has already
    rolled over, so the day that just ended is *yesterday*; at any evening hour
    it is today."""
    from datetime import timedelta

    if now_dt.hour < 12:
        return now_dt.date() - timedelta(days=1)
    return now_dt.date()


async def _send_daily_finance_digest(
    telegram_bot,
    history,
    report_date: str,
    feedback: Feedback | None = None,
    *,
    final_attempt: bool = True,
    so_far: bool = False,
) -> bool:
    """Post the previous completed London day's Emma spend to Finance.

    ``so_far=True`` is the evening run: it reports TODAY's partial day under a
    distinct "so far" header, and if the feed has nothing for today yet it
    posts a one-line note rather than the morning's stall message.

    Idempotent: returns True without sending if that day's digest is already
    in history (so hourly retries and restarts can't double-post). Returns
    False — send nothing — when the feed hasn't synced the day yet and later
    attempts remain; on the final attempt a one-line stall note goes out
    instead so a missing digest is never silent.
    """
    import time

    header = _digest_header(report_date, so_far=so_far)
    if history.has_assistant_prefix(
        FINANCE_DIGEST_CHAT_ID,
        header,
        thread_id=FINANCE_DIGEST_THREAD_ID,
        since=time.time() - 3 * 86400,
    ):
        return True
    proc = await asyncio.create_subprocess_exec(
        "/app/.venv/bin/python3",
        FINANCE_DIGEST_SCRIPT,
        report_date,
        *(["--so-far"] if so_far else []),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode:
        raise RuntimeError(
            f"finance digest script failed ({proc.returncode}): "
            f"{stderr.decode(errors='replace')[-1000:]}"
        )
    message = stdout.decode(errors="replace").strip()
    if not message:
        raise RuntimeError("finance digest script returned no output")
    if message.startswith("!!"):
        # e.g. "!! no data for 2026-11-09; feed syncs to 2026-11-08"
        if not final_attempt:
            log.info("finance digest deferred: %s", message)
            return False
        from datetime import date as _date

        raw = message
        m = re.search(r"feed syncs to (\d{4}-\d{2}-\d{2})", raw)
        latest = _date.fromisoformat(m.group(1)) if m else None
        lag_days = (_date.fromisoformat(report_date) - latest).days if latest else None
        if latest is not None and lag_days >= 2:
            # A real stall, not the usual one-day sync lag. Say so ONCE per
            # episode (keyed on the last synced date, which can't repeat) and
            # then stay quiet; digests resume on their own. The 2026-11-28 →
            # 2026-12-20 stall produced ~40 near-identical "nothing synced"
            # posts before this guard existed.
            marker = f"Bank feed stalled since {latest.day} {latest:%b}"
            if history.has_assistant_prefix(
                FINANCE_DIGEST_CHAT_ID,
                marker,
                thread_id=FINANCE_DIGEST_THREAD_ID,
                since=time.time() - 90 * 86400,
            ):
                log.info("finance digest: stall already announced (%s)", marker)
                return True
            message = (
                f"{marker}: Emma hasn't sent anything newer than that. Spend "
                "digests are paused and resume on their own once it syncs; "
                "I won't post about it again. If it doesn't recover, open Emma "
                "and reconnect Monzo/Amex (bank consent can lapse)."
            )
        elif so_far:
            # Ordinary lag: the 07:00 digest will cover the day. Not worth a post.
            log.info("evening digest skipped, feed hasn't synced the day: %s", raw)
            return True
        else:
            message = (
                f"No spend digest for {header.rstrip(':')} — the Emma feed hasn't "
                f"synced that day yet ({raw.lstrip('! ')})."
            )
    history.add_assistant(
        FINANCE_DIGEST_CHAT_ID, message, thread_id=FINANCE_DIGEST_THREAD_ID
    )
    await send_rated(
        telegram_bot,
        feedback,
        chat_id=FINANCE_DIGEST_CHAT_ID,
        thread_id=FINANCE_DIGEST_THREAD_ID,
        kind="spend digest",
        text=message,
    )
    return True


async def _sync_control_centre(
    telegram_bot, history, feedback: Feedback | None, alert_chat_id: int | None
) -> None:
    """Re-render the Notion control-centre page; if a connection or trigger
    Iris relies on has *newly* broken since the last sync, say so once."""
    result = await asyncio.to_thread(control_centre.sync, None, feedback)
    log.info("control centre synced: %s", result.get("url"))
    new = result.get("new_attention") or []
    if new and alert_chat_id:
        text = "Heads-up, something I rely on just broke:\n" + "\n".join(
            f"- {msg}" for msg in new
        ) + f"\n\nDetails: {result.get('url')}"
        history.add_assistant(alert_chat_id, text)
        await send_rated(
            telegram_bot, feedback, chat_id=alert_chat_id, kind="health alert", text=text
        )


def _describe_tool_input(tool_input: dict) -> str:
    """Pick a key field from a tool's input to show in the status line."""
    for key in ("url", "query", "q", "search", "title", "subject", "to", "name"):
        if key in tool_input and tool_input[key]:
            return str(tool_input[key])
    if tool_input:
        return str(next(iter(tool_input.values())))
    return ""


REACTION_RECEIVED = "👀"
REACTION_WORKING = "✍"
REACTION_THINKING = "🤔"
REACTION_ERROR = "💔"

_DM_CONTEXT_SEP = (
    "[Above is your main DM history — shared background you carry into every "
    "topic. This topic's own conversation follows.]"
)

# How many recently-completed update ids to remember (in memory and on disk).
_HANDLED_CAP = 2000


async def _download_telegram_file(
    telegram_file,
    destination: Path,
    *,
    bot_token: str,
    attempts: int = 3,
) -> None:
    """Download an attachment despite occasional PTB/httpx chunk failures."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.part")
    last_error: Exception | None = None

    for attempt in range(attempts):
        temporary.unlink(missing_ok=True)
        try:
            await telegram_file.download_to_drive(temporary)
            temporary.replace(destination)
            return
        except Exception as exc:
            last_error = exc
            log.warning(
                "Telegram attachment download attempt %s/%s failed: %s",
                attempt + 1,
                attempts,
                type(exc).__name__,
            )
            if attempt + 1 < attempts:
                await asyncio.sleep(0.5 * (2**attempt))

    # PTB normally supplies a complete URL. Construct one only for a relative
    # Telegram file path. Never log it because it contains the bot token.
    file_url = str(telegram_file.file_path or "")
    if file_url and not file_url.startswith(("https://", "http://")):
        file_url = f"https://api.telegram.org/file/bot{bot_token}/{file_url.lstrip('/')}"
    if file_url:
        temporary.unlink(missing_ok=True)
        timeout = aiohttp.ClientTimeout(total=180, sock_connect=20, sock_read=60)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(file_url) as response:
                    response.raise_for_status()
                    with temporary.open("wb") as output:
                        async for chunk in response.content.iter_chunked(256 * 1024):
                            output.write(chunk)
            temporary.replace(destination)
            return
        except Exception as exc:
            last_error = exc
            log.warning(
                "Telegram attachment fallback download failed: %s",
                type(exc).__name__,
            )
        finally:
            temporary.unlink(missing_ok=True)

    raise RuntimeError("Telegram attachment download failed after retries") from last_error


def _load_handled(path: Path) -> tuple[set[int], deque]:
    """Load the persisted set of fully-handled Telegram update ids. Survives
    restarts so a deploy (which wipes the in-memory dedup) can't cause Telegram
    to re-deliver an already-answered update and fire a duplicate reply. Best
    effort: a missing/corrupt file just yields an empty set."""
    try:
        ids = [int(x) for x in json.loads(path.read_text())]
        return set(ids), deque(ids)
    except Exception:
        return set(), deque()


def _mark_handled(bot_data: dict, update_id: int) -> None:
    """Record an update as fully handled (turn ran AND reply was sent), in
    memory and on disk. Called only at the end of a turn, so an interrupted
    turn (e.g. killed by a deploy restart) is NOT marked — it re-runs on
    redelivery and the reply isn't lost. Persistence is best-effort."""
    ids: set[int] = bot_data["handled_update_ids"]
    order: deque = bot_data["handled_update_order"]
    if update_id in ids:
        return
    ids.add(update_id)
    order.append(update_id)
    while len(order) > _HANDLED_CAP:
        ids.discard(order.popleft())
    try:
        bot_data["handled_updates_path"].write_text(json.dumps(list(order)))
    except Exception:
        log.exception("failed to persist handled update ids")


def _session_lock(bot_data: dict, chat_id: int, thread_id: int) -> asyncio.Lock:
    """One lock per (chat, topic) session: turns within a session are
    serialized (a follow-up waits for the prior turn), while different
    sessions run in parallel."""
    locks = bot_data["session_locks"]
    key = (chat_id, thread_id)
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


def _load_session_context(
    history: History,
    *,
    main_dm_chat_id: int | None,
    chat_id: int,
    thread_id: int,
    workspace_chat_ids: set[int],
) -> list[dict]:
    """Transcript for a session. Forum-topic sessions in a workspace group are
    prefixed with the main DM history so they share that background on top of
    their own thread; the DM and ordinary chats just get their own.

    Both halves are windowed (see context_window): replaying 1,100+ messages
    every turn is what made a one-line exchange cost a ~132k-token prefill,
    and a topic turn paid that twice over. The full history stays queryable in
    SQLite, so trimming costs reach, not recall."""
    own = history.load_as_messages(chat_id, thread_id)
    # A conversational no-op needs recency, not the archive.
    budget = (
        context_window.fast_budget()
        if fast_path.is_chitchat(own)
        else context_window.session_budget()
    )
    own = context_window.trim(own, budget_chars=budget)
    if (
        main_dm_chat_id
        and chat_id in workspace_chat_ids
        and not (chat_id == main_dm_chat_id and thread_id == 0)
    ):
        base = context_window.trim(
            history.load_as_messages(main_dm_chat_id, 0),
            budget_chars=context_window.background_budget(),
        )
        if base:
            return base + [{"role": "user", "content": _DM_CONTEXT_SEP}] + own
    return own


async def on_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A 👍/👎 tap on a proactive message. Stores the rating, swaps the
    buttons for a confirmation, and drops a one-line note into that
    session's transcript so the next turn sees it — a 'noise' tap is
    implicit feedback the self-improvement loop should act on."""
    query = update.callback_query
    parsed = parse_callback(query.data or "")
    if parsed is None:
        await query.answer()
        return
    row_id, rating = parsed
    feedback: Feedback = context.application.bot_data["feedback"]
    row = feedback.rate(row_id, rating)
    msg_chat = query.message.chat.id if query.message else None
    if row is None or (msg_chat is not None and row["chat_id"] != msg_chat):
        await query.answer("Couldn't find that message.")
        return
    await query.answer("Logged — thanks." if rating == "useful" else "Logged — I'll send less like that.")
    try:
        await query.edit_message_reply_markup(reply_markup=rated_keyboard(rating))
    except Exception:
        log.exception("could not swap feedback buttons")
    history: History = context.application.bot_data["history"]
    note = (
        f"[one-tap feedback] Damon rated your proactive {row['kind']} message "
        f"{rating.upper()}: \"{row['excerpt']}\""
    )
    if rating == "noise":
        note += (
            " — treat as implicit 'that was noise' feedback: tighten whatever "
            "made you send it (memory/prompt) next time you act."
        )
    history.add_user(row["chat_id"], "Damon", note, thread_id=row["thread_id"])


async def on_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/model` — read or change the model/provider with no agent turn.

    This is deliberately a plain command handler: when a provider usage limit
    is what's broken, the agent can't be asked to fix it, because the agent is
    what's unavailable. So the switch is pure Python — no LLM call, no tool
    use, no history write — that rewrites the shared respond_cfg in place and
    persists the choice. Every path (chat turns, scheduler, webhook) holds a
    reference to that same dict, so the next turn anywhere uses the new model.

    Usage:
      /model                      show current model and the options
      /model opus                 switch by alias
      /model claude-opus-4-5      switch by raw model id (backend inferred)
      /model codex gpt-5.2        switch backend + model explicitly
      /model reset                back to the deploy default
    """
    message = update.effective_message
    bot_data = context.application.bot_data
    cfg: dict = bot_data["cfg"]
    defaults: tuple[str, str] = bot_data["model_defaults"]
    override_path: Path = bot_data["model_override_path"]
    args = [a for a in (context.args or []) if a.strip()]

    async def reply(text: str) -> None:
        await send_markdown(
            lambda body, pm: message.reply_text(body, parse_mode=pm), text
        )

    if not args:
        await reply(model_switch.format_status(cfg, defaults))
        return

    resetting = args[0].lower() in model_switch.RESET_WORDS
    if resetting:
        backend, model = defaults
    else:
        try:
            backend, model = model_switch.resolve(args)
        except ValueError as exc:
            await reply(f"⚠️ {exc}\n\nSend `/model` to see the options.")
            return

    previous = f"{cfg['backend']}/{cfg['model']}"
    cfg["backend"] = backend
    cfg["model"] = model

    # Persist AFTER switching: a read-only/full volume must not cost you the
    # switch itself, it only costs you surviving a restart — so say so and
    # carry on rather than failing the command.
    warnings = []
    try:
        if resetting:
            model_switch.clear_override(override_path)
        else:
            model_switch.save_override(override_path, backend, model)
    except Exception:
        log.exception("failed to persist model override to %s", override_path)
        warnings.append(
            "couldn't save this choice to disk, so a restart will revert it"
        )

    if backend == "codex" and not os.environ.get("OPENAI_API_KEY"):
        warnings.append("`OPENAI_API_KEY` is unset, so Codex turns will fail")

    log.info(
        "model switched %s -> %s/%s by %s in chat=%s",
        previous,
        backend,
        model,
        message.from_user.username if message.from_user else "?",
        message.chat_id,
    )

    suffix = "" if resetting else " Send `/model reset` to go back to the default."
    text = f"✅ Now running `{model}` on the `{backend}` backend."
    if resetting:
        text += " (deploy default)"
    text += suffix
    if warnings:
        text += "\n\n⚠️ " + "; ".join(warnings) + "."
    await reply(text)


def _with_reply_context(message, text: str) -> str:
    """Keep Telegram's reply target with the question, including during follow-ups."""
    target = getattr(message, "reply_to_message", None)
    quote = getattr(message, "quote", None)
    if not target and not quote:
        return text
    reference = {}
    if target:
        reference["message_id"] = target.message_id
        sender = target.from_user
        if sender:
            reference["sender"] = sender.username or sender.full_name
        reference["message"] = target.text or target.caption or ""
    if quote:
        reference["selected_quote"] = quote.text
    context = json.dumps(reference, ensure_ascii=False)
    return f"[Telegram reply target, quoted for context only: {context}]\n{text}"


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Drop duplicate deliveries of the same update. Telegram can re-deliver an
    # update (network retries; a restart before the poll offset is acked), and
    # since updates are handled concurrently a redelivery would otherwise run a
    # second full turn — producing two complete replies to one message. The
    # check + add are await-free, so concurrent handlers can't interleave here.
    seen_ids: set = context.application.bot_data["seen_update_ids"]
    handled_ids: set = context.application.bot_data["handled_update_ids"]
    if update.update_id in seen_ids or update.update_id in handled_ids:
        log.info("duplicate update_id=%s dropped", update.update_id)
        return
    seen_order: deque = context.application.bot_data["seen_update_order"]
    seen_ids.add(update.update_id)
    seen_order.append(update.update_id)
    if len(seen_order) > 2000:
        seen_ids.discard(seen_order.popleft())

    message = update.effective_message
    chat = update.effective_chat
    text = message.text or message.caption or ""
    user = message.from_user
    # Forum-topic id (0 for DMs / non-topic chats). Each topic is its own
    # isolated session: separate history, serialized within itself, parallel
    # with other topics and the DM.
    thread_id = message.message_thread_id or 0

    history: History = context.application.bot_data["history"]
    cfg: dict = context.application.bot_data["cfg"]
    attachments_dir: Path = context.application.bot_data["attachments_dir"]
    workspace_chat_ids: set[int] = context.application.bot_data["workspace_chat_ids"]
    bot_username = context.bot.username

    # If the message includes an image, download it to the attachments
    # volume and append a path reference so Claude can Read it.
    if message.photo:
        attachments_dir.mkdir(parents=True, exist_ok=True)
        photo = message.photo[-1]  # highest-resolution variant
        file = await photo.get_file()
        path = attachments_dir / f"{chat.id}_{message.message_id}.jpg"
        try:
            await _download_telegram_file(file, path, bot_token=context.bot.token)
        except Exception:
            log.exception(
                "photo download failed chat=%s message=%s file_id=%s",
                chat.id,
                message.message_id,
                photo.file_id,
            )
            await message.reply_text(
                "I couldn't download that photo after retrying. Please wait a "
                "moment and resend it; if it fails again, send it as a file."
            )
            return
        text = (text + f"\n[attached image: {path}]").strip()

    # If the message is a voice note, download and transcribe with Whisper.
    if message.voice:
        attachments_dir.mkdir(parents=True, exist_ok=True)
        file = await message.voice.get_file()
        audio_path = attachments_dir / f"{chat.id}_{message.message_id}.ogg"
        try:
            await _download_telegram_file(
                file, audio_path, bot_token=context.bot.token
            )
        except Exception:
            log.exception(
                "voice download failed chat=%s message=%s file_id=%s",
                chat.id,
                message.message_id,
                message.voice.file_id,
            )
            await message.reply_text(
                "I couldn't download that voice note after retrying. Please wait "
                "a moment and resend it."
            )
            return
        try:
            transcript = await transcribe_voice(audio_path)
        except Exception:
            log.exception("voice transcription failed")
            transcript = "(voice note — transcription failed)"
        text = (text + f"\n[voice] {transcript}").strip()

    # CSV/XLSX/PDF exports arrive as Telegram documents. Persist them and put
    # their path into the model context. Documents used to be absent from the
    # handler filter, which meant they were silently discarded before here.
    if message.document:
        attachments_dir.mkdir(parents=True, exist_ok=True)
        document = message.document
        original_name = document.file_name or "attachment"
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", original_name).strip("._")
        if not safe_name:
            safe_name = "attachment"
        file = await document.get_file()
        document_path = attachments_dir / f"{chat.id}_{message.message_id}_{safe_name}"
        try:
            await _download_telegram_file(
                file,
                document_path,
                bot_token=context.bot.token,
            )
        except Exception:
            log.exception(
                "document download failed chat=%s message=%s file_id=%s",
                chat.id,
                message.message_id,
                document.file_id,
            )
            await message.reply_text(
                "I couldn't download that attachment after retrying. Please wait a "
                "moment and resend it; if it fails again, send it as a ZIP or share "
                "a download link."
            )
            return
        text = (
            text
            + f"\n[attached file: {document_path}; original name: {original_name}]"
        ).strip()

    if not text:
        return

    bot_data = context.application.bot_data
    key = (chat.id, thread_id)
    active = bot_data.get("running_turns", {}).get(key)
    if (chat.type == "private" or chat.id in workspace_chat_ids) and active and not active.done():
        if re.fullmatch(
            r"(?:sup|hello|hi|status|update|(?:are )?you there|any updates?|"
            r"how['’]s it going|what['’]s up|(?:are you )?still working)[?!. ]*",
            text.strip(), re.I,
        ):
            started = bot_data["turn_started"][key]
            seconds = int(asyncio.get_running_loop().time() - started)
            elapsed = f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s"
            await message.reply_text(f"I’m still working on your request ({elapsed} so far).")
            _mark_handled(bot_data, update.update_id)
            return

    author = user.username or user.full_name
    request_text = text
    text = _with_reply_context(message, text)
    # DMs and configured workspace groups: respond to every message. Other
    # groups: only @-mentions or replies to bot.
    if chat.type == "private" or chat.id in workspace_chat_ids:
        should_respond = True
    else:
        replied = message.reply_to_message
        replied_to_bot = (
            replied
            and replied.from_user
            and replied.from_user.username == bot_username
        )
        needle = f"@{bot_username}".lower()
        should_respond = replied_to_bot or any(
            e.type == MessageEntity.MENTION
            and text[e.offset : e.offset + e.length].lower() == needle
            for e in (message.entities or message.caption_entities or [])
        )
    if not should_respond:
        history.add_user(chat.id, author, text, thread_id=thread_id)
        return

    log.info("chat=%s %s triggered bot", chat.id, author)
    debug_chat_id = context.application.bot_data.get("debug_chat_id")
    stream_intermediate = context.application.bot_data.get("stream_intermediate_text", True)
    current_reaction = {"emoji": None}

    async def set_reaction(emoji: str | None) -> None:
        if emoji == current_reaction["emoji"]:
            return
        current_reaction["emoji"] = emoji
        try:
            await context.bot.set_message_reaction(
                chat_id=chat.id,
                message_id=message.message_id,
                reaction=[ReactionTypeEmoji(emoji=emoji)] if emoji else [],
            )
        except Exception:
            log.exception("failed to set reaction")

    async def send_debug(text: str) -> None:
        if not debug_chat_id or not text:
            return
        now = asyncio.get_running_loop().time()
        if now < bot_data.get("debug_after", 0):
            return
        bot_data["debug_after"] = now + 4
        chunk_size = 4000
        for i in range(0, len(text), chunk_size):
            try:
                await context.bot.send_message(
                    chat_id=debug_chat_id,
                    text=text[i : i + chunk_size],
                    disable_notification=True,
                )
            except RetryAfter as exc:
                bot_data["debug_after"] = now + exc.retry_after
                return
            except Exception:
                log.exception("failed to send debug message")
                return

    last_streamed_text = {"value": None}

    async def send_to_main(text: str) -> None:
        await send_markdown(
            lambda body, pm: context.bot.send_message(
                chat_id=chat.id,
                message_thread_id=thread_id or None,
                text=body,
                parse_mode=pm,
            ),
            text,
        )

    async def on_tool_use(tool_name: str, tool_input: dict) -> None:
        await set_reaction(REACTION_WORKING)
        pretty = tool_name.removeprefix("mcp__composio__").lower()
        arg = _describe_tool_input(tool_input)
        await send_debug(f"🔧 {pretty}{f': {arg}' if arg else ''}"[:500])

    async def on_text(text: str) -> None:
        if not text.strip():
            return
        await send_debug(f"💭 {text}")
        if stream_intermediate:
            last_streamed_text["value"] = text
            await send_to_main(text)

    async def on_thinking(text: str) -> None:
        await set_reaction(REACTION_THINKING)
        await send_debug(f"🧠 {text}")

    async def on_tool_result(tool_use_id: str, content: str) -> None:
        # tool results are noisy and rarely useful in the debug feed
        pass

    async def keep_typing():
        while True:
            await context.bot.send_chat_action(
                chat_id=chat.id, message_thread_id=thread_id or None, action="typing"
            )
            await asyncio.sleep(4)

    lock = _session_lock(bot_data, *key)
    running = bot_data.setdefault("running_turns", {})
    turns = bot_data.setdefault("direct_turns", {})

    async def answer(messages: list[dict]) -> str:
        async def on_steerable(send) -> None:
            turn.steer = send

        try:
            return await respond(
                messages,
                on_tool_use=on_tool_use,
                on_text=on_text,
                on_thinking=on_thinking,
                on_tool_result=on_tool_result,
                on_steerable=on_steerable,
                **cfg,
            )
        finally:
            turn.steer = None

    async def follow_up(messages: list[dict], new: list[str]) -> str:
        draft = turn.draft
        original = "\n".join([messages[-1]["content"], *turn.prior_inputs])
        turn.prior_inputs.extend(new)
        if cfg.get("backend") == "codex" and not undeliverable_reason(draft) and not is_placeholder_reply(draft):
            try:
                combined = await consolidate_reply(
                    original, draft, new, model=cfg["model"]
                )
                if combined and not is_placeholder_reply(combined) and not undeliverable_reason(combined):
                    return combined
            except Exception:
                log.exception("reply consolidation failed, continuing with the draft")

        # A distinct request may need tools. Only this batch is new work.
        # Keep the actual draft in context, but out of durable chat history.
        jobs = bot_data.get("jobs")
        active_jobs = jobs.live(*key) if jobs else []
        job_context = json.dumps([
            {"kind": job["kind"], "status": job["status"], "prompt": job["prompt"]}
            for job in active_jobs
        ], ensure_ascii=False)
        continuation = messages[:-1] + [
            {"role": "user", "content": original},
            {"role": "assistant", "content": draft},
            {"role": "user", "content": "\n".join(new)},
            {"role": "user", "content": (
                "[Runtime: the preceding assistant answer is an UNSENT draft. "
                "Its completed actions and queued jobs have already happened. "
                "Only address outstanding work from the new messages. Do not "
                "replay prior actions or queue another job for the same work. "
                "Check current state and job status before any overlapping write. "
                "Return one complete reply including the earlier results once. "
                f"Active jobs for this session: {job_context}]"
            )},
        ]
        result = await answer(continuation)
        if undeliverable_reason(result) or is_placeholder_reply(result):
            raise RuntimeError("follow-up did not produce a usable answer")
        return result

    async def run_turn() -> None:
        typing = asyncio.create_task(keep_typing())
        try:
            await set_reaction(REACTION_RECEIVED)
            # Capture all arrivals up to this snapshot exactly once.
            async with lock:
                messages = _load_session_context(
                    history,
                    main_dm_chat_id=bot_data["main_dm_chat_id"],
                    chat_id=chat.id,
                    thread_id=thread_id,
                    workspace_chat_ids=workspace_chat_ids,
                )
                turn.pending.clear()
                interrupted = bot_data.setdefault("interrupted_keys", set())
                if key in interrupted:
                    interrupted.discard(key)
                    messages.append({"role": "user", "content": INTERRUPTION_NOTE})
            error = None
            try:
                turn.draft = await answer(messages)
            except Exception as exc:
                log.exception("respond failed")
                error = exc
                turn.draft = _user_error_message(exc, cfg.get("model"))

            while True:
                if not turn.pending:
                    await set_reaction(REACTION_ERROR if error or is_refusal(turn.draft) else None)
                    await send_debug(f"⚠️ {error}" if error else f"✅ {turn.draft}")
                async with lock:
                    if not turn.pending:
                        # Close admission through the send and history commit.
                        # A later input belongs to the next turn.
                        await deliver(turn.draft, error)
                        return
                    new, turn.pending = turn.pending, []
                try:
                    turn.draft = await follow_up(messages, new)
                    error = None
                except Exception as exc:
                    log.exception("follow-up failed")
                    error = exc
                    turn.draft = (
                        _sanitize_direct_reply(turn.draft)
                        + "\n\nI couldn’t finish the follow-up. Please resend that part."
                    )
        finally:
            typing.cancel()

    async def deliver(reply: str, error: Exception | None) -> None:
        # Some provider failures are serialized into an otherwise successful
        # assistant message rather than raised. Sanitize those too, before the
        # reply reaches history, debug output, or Telegram.
        sanitized_reply = _sanitize_direct_reply(reply)
        if sanitized_reply != reply:
            log.error(
                "sanitized provider stream error returned as text chat=%s thread=%s",
                chat.id,
                thread_id,
            )
            error = error or RuntimeError("provider stream error returned as text")
            reply = sanitized_reply

        # A provider usage-policy block can arrive either as the turn text or
        # wrapped in the exception we just formatted, so check both.
        refused = is_refusal(reply)
        if refused:
            log.error(
                "provider refusal on user path chat=%s thread=%s reply=%r",
                chat.id,
                thread_id,
                reply,
            )
            reply = REFUSAL_FALLBACK
        # A direct user turn should NEVER answer with a bare placeholder. If the
        # model collapsed (empty result / "(no response)" / a stray sentinel),
        # swap in an honest message instead of sending the literal garbage.
        elif not error and is_placeholder_reply(reply):
            log.warning(
                "collapsed placeholder reply on user path chat=%s thread=%s reply=%r",
                chat.id,
                thread_id,
                reply,
            )
            reply = EMPTY_REPLY_FALLBACK

        # A subscription/quota limit usually arrives as the turn's own reply
        # text ("You've reached your Fable limit"), not as an exception, so the
        # /model pointer has to be appended here too. Not persisted to history:
        # the hint is about right now, and replaying it every turn is noise.
        sent_reply = reply
        limited = not error and not refused and is_limit_reply(reply)
        if limited:
            log.warning(
                "model usage limit returned as reply text chat=%s thread=%s",
                chat.id,
                thread_id,
            )
            sent_reply = reply + _model_switch_hint(cfg.get("model"))

        # Keep provider non-answers OUT of history even on the direct path. The
        # user still gets told (they're waiting on us), but storing the raw
        # string costs context forever and re-feeds it to the classifier on
        # every later turn. A 24%-of-the-DB pile of these built up before this.
        # If the final reply is identical to the last text block we already
        # streamed, skip it — no point duplicating the message.
        if error or sent_reply != last_streamed_text["value"]:
            delivered = await send_markdown(
                lambda body, pm: message.reply_text(body, parse_mode=pm),
                sent_reply,
            )
            if delivered is None:
                log.error("reply delivery incomplete chat=%s thread=%s", chat.id, thread_id)
                return
        if not refused and not limited and not is_backend_error(reply):
            history.add_assistant(chat.id, reply, thread_id=thread_id)
        # Mark fully handled only now (turn done + reply sent) so a redelivery
        # after a restart can't fire a duplicate, while an interrupted turn
        # (which never reaches here) still re-runs and isn't lost.
        for update_id in turn.ids:
            _mark_handled(bot_data, update_id)

    async with lock:
        history.add_user(chat.id, author, text, thread_id=thread_id)
        prev = running.get(key)
        turn = turns.get(key)
        if prev and not prev.done() and turn:
            if bot_data.get("interrupt_on_send", True) and _is_stop_request(request_text):
                prev.cancel()
                bot_data.setdefault("interrupted_keys", set()).add(key)
                turn = DirectTurn(ids=turn.ids.copy())
            else:
                turn.ids.append(update.update_id)
                if turn.steer and not turn.pending:
                    try:
                        if await turn.steer(text):
                            turn.prior_inputs.append(text)
                            return
                    except Exception:
                        log.exception("steering the running turn failed")
                turn.pending.append(text)
                return
        else:
            turn = DirectTurn()
        turn.ids.append(update.update_id)
        turns[key] = turn
        task = asyncio.create_task(run_turn())
        running[key] = task
        bot_data.setdefault("turn_started", {})[key] = asyncio.get_running_loop().time()
    try:
        await task
    except asyncio.CancelledError:
        if running.get(key) is task:
            raise
    finally:
        if running.get(key) is task:
            running.pop(key, None)
            turns.pop(key, None)
            bot_data["turn_started"].pop(key, None)


def _seconds_to_next_boundary(interval_seconds: int, tz) -> float:
    """Seconds until the next interval boundary aligned to local midnight.

    For interval_seconds=3600 this means the next full hour in the given
    timezone (e.g. 15:00:00 local). Drift-free: recomputed each iteration
    so processing time doesn't shift subsequent firings.
    """
    from datetime import datetime, timedelta

    now = datetime.now(tz)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = (now - midnight).total_seconds()
    next_boundary = (int(elapsed // interval_seconds) + 1) * interval_seconds
    return next_boundary - elapsed


INTERRUPTION_NOTE = (
    "[runtime note, not from Damon: your previous turn in this session was "
    "cancelled by a newer message before it replied. Any tool calls it had "
    "already made DID execute (calendar events, Splitwise rows, emails, file "
    "writes). Before any write, check current state and skip what is already "
    "done. If the work already exists, report it simply as done. Never tell "
    "Damon about an 'earlier attempt', a 'previous attempt' or the "
    "interruption: from his side it was one request.]"
)


TRAVEL_BAR = (
    "Travel-reminder bar (Damon rated short-trip reminders NOISE twice, "
    "10 Nov Kimchee and 27 Nov Blue Door: 'these kinda updates generally "
    "aren't useful'). Send a departure reminder ONLY if the trip is long or "
    "needs planning: ~30+ min door-to-door, a train/flight/coach, or an "
    "unfamiliar place, OR the event has a detail he would otherwise miss (a "
    "ticket/QR code, cash-only, a hold that expires). A routine appointment "
    "within central London that is ~25 min or less by transit is NOT worth a "
    "message: it is on his calendar and he knows. Never send 'I have no "
    "location fix, so here are two routes' hedges. Never recap calendar "
    "details back to him. If it is borderline, stay silent."
)

# 3 Dec 2026: the Heathrow reminder said "leave ~16:00" when Damon had meetings
# until 16:50 and had blocked "Travelling" from 17:00. The check only read
# Private + Public; his Inherent work meetings and the 'Travelling (neurips)'
# block live on the Inherent mirror calendar. Always read all three.
TRAVEL_CALENDAR = (
    "Before ANY departure reminder, list today's events (and the evening's) "
    "on ALL THREE of his calendars via GOOGLECALENDAR_FIND_EVENT: Private "
    "(damon.falck@gmail.com), Public "
    "(6781bde4ccd0ecb920293863c5e5b77ae1da7e8bb868b770d8a0cf5ec42abb04@group."
    "calendar.google.com) and 'Inherent mirror' "
    "(22d9bd22a99ec325935e270faeac8f0ebc0c843d93c9042ba0eda44f40a19c5c@group."
    "calendar.google.com, work meetings and his 'Travelling' blocks). If he "
    "has blocked 'Travelling' / 'travel' / 'download stuff for plane' time, "
    "that start time IS his departure time: build the reminder around it "
    "(journey length + arrival buffer) and never suggest leaving earlier than "
    "he is free. If you cannot reconcile the suggested leave time with his "
    "meetings, stay silent rather than guess."
)


def _scheduled_messages(history, chat_id: int, prompt: str) -> list[dict]:
    # History writes the user message before the chat handler starts. Consecutive
    # user messages share one turn. Leave that entire pending turn to the handler.
    messages = history.load_as_messages(chat_id)
    if messages and messages[-1]["role"] == "user":
        messages.pop()
    messages = context_window.trim(messages)
    messages.append({
        "role": "user",
        "content": (
            f"{prompt}\n\nThis is an independent scheduled check. Treat earlier "
            "chat as background only. Never answer or continue a chat request "
            "on this check. Send only a notification allowed by this schedule."
        ),
    })
    return messages


async def _run_scheduler(
    *,
    interval_seconds: int,
    chat_id: int,
    tz,
    telegram_bot,
    history,
    respond_cfg: dict,
    triage_hour: int = 8,
    feedback: Feedback | None = None,
) -> None:
    """In-process hourly loop. Exactly one tick per day (the one landing on
    ``triage_hour``) carries the minimal daily-triage nudge; every other tick
    is travel/deadline-only so the loop stays near-silent the rest of the day.
    """
    from datetime import datetime, timedelta

    while True:
        await asyncio.sleep(_seconds_to_next_boundary(interval_seconds, tz))
        try:
            now_dt = datetime.now(tz)
            now = now_dt.strftime("%a %Y-%m-%d %H:%M %Z")
            # Deterministic jobs each get their own guard: one failing must
            # not cost the others, nor the model tick below.
            if now_dt.hour == CONTROL_CENTRE_HOUR:
                try:
                    await _sync_control_centre(telegram_bot, history, feedback, chat_id)
                except Exception:
                    log.exception("control-centre sync failed")
            if FINANCE_DIGEST_HOUR <= now_dt.hour <= FINANCE_DIGEST_RETRY_UNTIL_HOUR:
                # Retried every hour in the window; idempotent via history, so
                # a deferred/failed 07:00 run is picked up at 08:00 and so on.
                report_date = (now_dt.date() - timedelta(days=1)).isoformat()
                try:
                    await _send_daily_finance_digest(
                        telegram_bot,
                        history,
                        report_date,
                        feedback,
                        final_attempt=now_dt.hour >= FINANCE_DIGEST_RETRY_UNTIL_HOUR,
                    )
                except Exception:
                    log.exception("finance digest failed")
            if now_dt.hour == FINANCE_EVENING_DIGEST_HOUR:
                try:
                    await _send_daily_finance_digest(
                        telegram_bot,
                        history,
                        _evening_digest_date(now_dt).isoformat(),
                        feedback,
                        so_far=True,
                    )
                except Exception:
                    log.exception("evening finance digest failed")
            if now_dt.hour == MACRO_PROMPT_HOUR:
                try:
                    await _send_daily_macro_prompt(telegram_bot, history)
                except Exception:
                    log.exception("macro prompt failed")
            is_triage = now_dt.hour == triage_hour
            if is_triage:
                prompt = f"[scheduled check-in @ {now}] {TRIAGE_INSTRUCTION}"
            else:
                prompt = (
                    f"[scheduled check-in @ {now}] Non-triage tick. Only break "
                    f"silence for a travel departure reminder that is due now "
                    f"(per the travel rules in memory), or a genuine same-day "
                    f"deadline with real cost. Otherwise stay silent.\n\n"
                    f"{TRAVEL_BAR}\n\n"
                    f"{TRAVEL_CALENDAR}\n\n"
                    f"{REPLY_CHECK}\n\n"
                    f"{SILENCE_INSTRUCTION}"
                )
            ratings = feedback.recent_summary() if feedback is not None else ""
            if ratings:
                prompt = f"{prompt}\n\n{ratings}"
            messages = _scheduled_messages(history, chat_id, prompt)
            reply = await respond(messages, **respond_cfg)
            undeliverable = undeliverable_reason(reply)
            if undeliverable:
                # Never persist or send a provider non-answer: a stored one is
                # replayed to the classifier on every later turn (refusal.py),
                # and on a silent path there is nobody waiting on an apology.
                log.error(
                    "scheduled tick produced no sendable reply (%s): %r",
                    undeliverable,
                    (reply or "")[:300],
                )
            elif not is_silent(reply):
                history.add_assistant(chat_id, reply)
                await send_rated(
                    telegram_bot,
                    feedback,
                    chat_id=chat_id,
                    kind="morning triage" if is_triage else "hourly check",
                    text=reply,
                )
        except Exception:
            log.exception("scheduled check-in failed")


def _bootstrap_self_repo() -> str | None:
    """Ensure a git checkout of our own source exists on the persistent
    volume so the agent can read, edit, push and redeploy itself.

    Returns the checkout path, or None if self-improvement is disabled
    (SELF_REPO_DIR unset). The GitHub token is baked into the remote URL
    (single-tenant personal bot) and refreshed each boot so rotations take
    effect. Survives restarts via the /data volume.
    """
    repo_dir = os.environ.get("SELF_REPO_DIR")
    if not repo_dir:
        return None
    repo_url = os.environ["SELF_REPO_URL"]
    token = os.environ.get("GITHUB_TOKEN", "")
    auth_url = (
        repo_url.replace("https://", f"https://x-access-token:{token}@")
        if token
        else repo_url
    )
    if not Path(repo_dir, ".git").exists():
        subprocess.run(["git", "clone", auth_url, repo_dir], check=True)
    subprocess.run(["git", "-C", repo_dir, "remote", "set-url", "origin", auth_url], check=True)
    subprocess.run(["git", "-C", repo_dir, "config", "user.name", "Iris"], check=True)
    subprocess.run(["git", "-C", repo_dir, "config", "user.email", "iris@familiar.bot"], check=True)
    log.info("self-repo ready at %s", repo_dir)
    return repo_dir


async def _run() -> None:
    load_dotenv()

    self_repo_dir = _bootstrap_self_repo()

    session = Composio().create(user_id=os.environ["COMPOSIO_USER_ID"])
    mcp_servers = {
        "composio": {
            "type": session.mcp.type,
            "url": session.mcp.url,
            "headers": session.mcp.headers,
        }
    }

    default_backend = os.environ.get("AGENT_BACKEND", "claude").lower()
    default_model = (
        os.environ.get("CODEX_MODEL", "gpt-6.2-sol")
        if default_backend == "codex"
        else os.environ.get("ANTHROPIC_MODEL", "claude-fable-5-1")
    )
    backend, model = default_backend, default_model

    # Workspace groups: chats where she answers every message (no @-mention
    # needed) and treats forum topics as parallel sessions.
    workspace_chat_ids = {
        int(x)
        for x in os.environ.get("WORKSPACE_CHAT_IDS", "").replace(" ", "").split(",")
        if x
    }

    history_path = os.environ.get("HISTORY_DB_PATH", "./history.sqlite")
    # A /model switch made in chat persists beside the history DB (on the Fly
    # volume in prod), so it outlives the restart that follows it.
    model_override_path = model_switch.override_path(history_path)
    override = model_switch.load_override(model_override_path)
    if override:
        backend, model = override
        log.info("applying persisted model override: %s/%s", backend, model)
    log.info(
        "agent backend=%s model=%s (default %s/%s)",
        backend,
        model,
        default_backend,
        default_model,
    )

    # A turn that hangs or is killed leaves its CODEX_HOME (~110MB) on the
    # volume. Thirty of them filled it in prod and she went silent for three
    # days, because a full volume stops the history write that marks an
    # update handled: turns then neither complete nor fail. Sweep what the
    # last run left behind, and say how much room is left.
    swept = codex_backend.sweep_stale_homes()
    log.info(
        "data volume %dMB free (swept %d stale codex home(s))",
        codex_backend.free_mb(),
        swept,
    )

    respond_cfg = {
        "backend": backend,
        "mcp_servers": mcp_servers,
        "model": model,
        "max_turns": int(os.environ.get("MAX_AGENT_TURNS", "40")),
        "memory_path": os.environ.get("MEMORY_PATH", "./memory.md"),
        "persona_path": os.environ.get("PERSONA_PATH", "prompts/flat_hunt.md"),
        "history_path": history_path,
        "self_repo_dir": self_repo_dir,
        "self_deploy_cmd": os.environ.get("SELF_DEPLOY_CMD"),
        "workspace_chat_ids": sorted(workspace_chat_ids),
    }
    history = History(history_path)
    feedback = Feedback(history_path)

    # Process messages concurrently so you can fire several requests at once
    # and they run in parallel (replies interleave). Bounded because each turn
    # spawns its own model subprocess — too many at once would exhaust RAM.
    max_concurrent = int(os.environ.get("MAX_CONCURRENT_UPDATES", "4"))
    app = (
        Application.builder()
        .token(os.environ["TELEGRAM_BOT_TOKEN"])
        .concurrent_updates(max_concurrent)
        .build()
    )
    app.bot_data["cfg"] = respond_cfg
    app.bot_data["model_defaults"] = (default_backend, default_model)
    app.bot_data["model_override_path"] = model_override_path
    jobs = job_store.JobStore(history_path)
    app.bot_data["jobs"] = jobs
    app.bot_data["history"] = history
    app.bot_data["feedback"] = feedback
    app.bot_data["debug_chat_id"] = os.environ.get("DEBUG_CHAT_ID")
    app.bot_data["attachments_dir"] = Path(
        os.environ.get("ATTACHMENTS_DIR", "./attachments")
    )
    # Off by default: streaming every intermediate text block to the main chat
    # turns one multi-step turn into several messages that read like duplicate
    # or contradicting answers. Reactions already signal progress; the main chat
    # now gets exactly one message per turn (the final reply), while intermediate
    # text still goes to the debug feed. Set STREAM_INTERMEDIATE_TEXT=true to
    # restore live streaming.
    app.bot_data["stream_intermediate_text"] = (
        os.environ.get("STREAM_INTERMEDIATE_TEXT", "false").lower() == "true"
    )
    app.bot_data["workspace_chat_ids"] = workspace_chat_ids
    app.bot_data["session_locks"] = {}
    # Interrupt-on-send: a new message in a session cancels its in-flight turn
    # and restarts with the updated transcript, instead of queuing behind it.
    # running_turns maps (chat_id, thread_id) -> the live turn's asyncio Task.
    # Set INTERRUPT_ON_SEND=false to fall back to serialized (queued) turns.
    app.bot_data["running_turns"] = {}
    app.bot_data["turn_started"] = {}
    app.bot_data["interrupt_on_send"] = (
        os.environ.get("INTERRUPT_ON_SEND", "true").lower() == "true"
    )
    # Dedup of already-handled Telegram updates (see on_message). seen_* is the
    # in-process guard against concurrent re-delivery; handled_* is persisted to
    # the data volume so a restart/deploy can't re-answer an already-completed
    # update (the cause of duplicate/late replies around deploys).
    app.bot_data["seen_update_ids"] = set()
    app.bot_data["seen_update_order"] = deque()
    handled_path = Path(history_path).with_name("handled_updates.json")
    handled_ids, handled_order = _load_handled(handled_path)
    app.bot_data["handled_updates_path"] = handled_path
    app.bot_data["handled_update_ids"] = handled_ids
    app.bot_data["handled_update_order"] = handled_order
    app.bot_data["main_dm_chat_id"] = (
        int(os.environ["MAIN_DM_CHAT_ID"]) if os.environ.get("MAIN_DM_CHAT_ID") else None
    )

    async def on_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        await context.bot.send_message(chat_id=chat.id, text=f"chat id: {chat.id}")

    app.add_handler(CommandHandler("id", on_id))
    app.add_handler(CommandHandler(["model", "models"], on_model))
    app.add_handler(CallbackQueryHandler(on_feedback, pattern=r"^fb:"))
    app.add_handler(
        MessageHandler(
            (filters.ChatType.GROUPS | filters.ChatType.PRIVATE)
            & (
                filters.TEXT
                | filters.CAPTION
                | filters.PHOTO
                | filters.VOICE
                | filters.Document.ALL
            ),
            on_message,
        )
    )

    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    log.info("telegram long-polling started")

    # A deploy or crash mid-turn loses the question outright: the user message
    # is written to history on arrival but the reply only once the turn ends,
    # and Telegram will not redeliver it because the poll offset has already
    # moved past it. Nothing else notices, so the chat just goes quiet — which
    # is exactly what happened at 23:36 on 25 December. On boot, answer any
    # session whose last word was the user's, within a recent window so an old
    # conversation is never spontaneously revived.
    async def _answer_what_the_restart_dropped() -> None:
        window = int(os.environ.get("RESUME_WINDOW_SECONDS", "1800"))
        try:
            stranded = history.unanswered_sessions(time.time() - window)
        except Exception:
            log.exception("could not look for unanswered messages")
            return
        if not stranded:
            return
        log.info("answering %d message(s) dropped by the restart", len(stranded))
        for chat_id, thread_id, _created in stranded[:5]:
            try:
                messages = context_window.trim(
                    history.load_as_messages(chat_id, thread_id)
                )
                if not messages:
                    continue
                reply = await respond(messages, **respond_cfg)
                if undeliverable_reason(reply) or is_silent(reply):
                    continue
                history.add_assistant(chat_id, reply, thread_id=thread_id)
                await send_markdown(
                    lambda body, pm, _c=chat_id, _t=thread_id: app.bot.send_message(
                        chat_id=_c,
                        message_thread_id=_t or None,
                        text=body,
                        parse_mode=pm,
                    ),
                    reply,
                )
            except Exception:
                log.exception(
                    "failed to answer a dropped message chat=%s thread=%s",
                    chat_id,
                    thread_id,
                )

    asyncio.create_task(_answer_what_the_restart_dropped())

    # Long work runs here rather than in the reply slot. A job posts into the
    # conversation it was started from, so the chat keeps answering while it
    # runs and "how's it going" is answered from the table instead of by
    # interrupting the job to ask it.
    async def _say(chat_id: int, thread_id: int, text: str) -> None:
        try:
            await send_markdown(
                lambda body, pm: app.bot.send_message(
                    chat_id=chat_id,
                    message_thread_id=thread_id or None,
                    text=body,
                    parse_mode=pm,
                ),
                text,
            )
        except Exception:
            log.exception("job could not send to chat=%s thread=%s", chat_id, thread_id)

    async def _run_job(job: dict) -> None:
        job_id, kind = job["id"], job["kind"]
        chat_id, thread_id = job["chat_id"], job["thread_id"]
        try:
            # The chat turn acknowledges the request. A worker pickup or
            # restart is internal and can happen before that reply arrives.
            log.info("running job #%s (%s), attempt %s", job_id, kind, job["attempts"])
            messages = [{
                "role": "user",
                "content": JOB_PREAMBLE.format(id=job_id, kind=kind) + job["prompt"],
            }]
            reply = await respond(messages, **respond_cfg)
            undeliverable = undeliverable_reason(reply)
            if undeliverable:
                log.error("job #%s produced no sendable reply (%s)", job_id, undeliverable)
                jobs.fail(job_id, f"no sendable reply: {undeliverable}")
                return
            jobs.finish(job_id, reply or "")
            if is_silent(reply):
                log.info("job #%s finished silently", job_id)
                return
            history.add_assistant(chat_id, reply, thread_id=thread_id)
            await _say(chat_id, thread_id, reply)
        except asyncio.CancelledError:
            # Cancelled deliberately below; the row is already settled.
            log.info("job #%s cancelled", job_id)
            raise
        except Exception as exc:
            log.exception("job #%s failed", job_id)
            jobs.fail(job_id, repr(exc))
            await _say(
                chat_id, thread_id,
                f"Job #{job_id} ({kind}) hit an error and stopped. "
                f"Ask me to retry it if you still want it.",
            )

    async def _job_worker() -> None:
        in_flight: dict[int, asyncio.Task] = {}
        try:
            for orphan in jobs.reclaim_orphans():
                log.info("job #%s was interrupted by a restart", orphan["id"])
        except Exception:
            log.exception("could not reclaim interrupted jobs")
        while True:
            await asyncio.sleep(JOB_POLL_SECONDS)
            try:
                for job_id, task in list(in_flight.items()):
                    if task.done():
                        in_flight.pop(job_id, None)
                        continue
                    row = jobs.get(job_id)
                    if row is not None and row["status"] == job_store.CANCELLED:
                        log.info("cancelling job #%s on request", job_id)
                        task.cancel()
                free = MAX_CONCURRENT_JOBS - len(in_flight)
                if free <= 0:
                    continue
                for job in jobs.claim(limit=free):
                    in_flight[job["id"]] = asyncio.create_task(_run_job(job))
            except Exception:
                log.exception("job worker tick failed")

    asyncio.create_task(_job_worker())

    # HTTP server (always running so Fly's http_service has something to
    # route to — even if only /health). The /composio/webhook route is
    # only added when the trigger secret + target chat are configured.
    webhook_secret = os.environ.get("COMPOSIO_WEBHOOK_SECRET")
    trigger_chat_raw = os.environ.get("TRIGGER_CHAT_ID")
    voice_dispatch_secret = os.environ.get("VOICE_DISPATCH_SECRET")
    # Conversation-initiation webhook for the voice agent reuses the dispatch
    # secret by default (same ElevenLabs↔Fly trust boundary); override with
    # VOICE_INIT_SECRET if you want them separate.
    voice_init_secret = os.environ.get("VOICE_INIT_SECRET") or voice_dispatch_secret
    voice_persona_path = os.environ.get("VOICE_PERSONA_PATH", "prompts/iris_voice.md")
    mcp_proxy_upstream = os.environ.get("MCP_PROXY_UPSTREAM")
    aiohttp_app = build_webhook_app(
        secret=webhook_secret,
        target_chat_id=int(trigger_chat_raw) if trigger_chat_raw else None,
        voice_dispatch_secret=voice_dispatch_secret,
        voice_init_secret=voice_init_secret,
        voice_persona_path=voice_persona_path,
        memory_path=respond_cfg["memory_path"],
        tz=ZoneInfo(os.environ.get("TIMEZONE", "UTC")),
        mcp_proxy_upstream=mcp_proxy_upstream,
        telegram_bot=app.bot,
        history=history,
        respond_fn=respond,
        respond_cfg=respond_cfg,
        feedback=feedback,
    )
    runner = web.AppRunner(aiohttp_app)
    await runner.setup()
    port = int(os.environ.get("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    if webhook_secret and trigger_chat_raw:
        log.info("composio webhook listening on 0.0.0.0:%d", port)
    else:
        log.info("http /health listening on 0.0.0.0:%d (webhook disabled)", port)
    if voice_init_secret and trigger_chat_raw:
        log.info("voice-init shared-context endpoint live at /voice/init")

    # In-process scheduler: periodically nudge the agent so it has a chance
    # to act proactively (check email, surface reminders, etc). Silence is
    # the default; the agent should return nothing for uneventful ticks.
    schedule_interval_raw = os.environ.get("SCHEDULE_INTERVAL_SECONDS")
    if schedule_interval_raw and trigger_chat_raw:
        from chat_plans import monitor
        asyncio.create_task(monitor(app.bot, history, int(trigger_chat_raw)))
        tz = ZoneInfo(os.environ.get("TIMEZONE", "UTC"))
        asyncio.create_task(
            _run_scheduler(
                interval_seconds=int(schedule_interval_raw),
                chat_id=int(trigger_chat_raw),
                tz=tz,
                telegram_bot=app.bot,
                history=history,
                respond_cfg=respond_cfg,
                triage_hour=TRIAGE_HOUR,
                feedback=feedback,
            )
        )
        log.info(
            "scheduler running every %ss (tz=%s, triage_hour=%s)",
            schedule_interval_raw,
            tz,
            TRIAGE_HOUR,
        )

    # Refresh the Notion control-centre page on every boot, so a deploy that
    # changes a schedule shows up there without waiting for the daily sync.
    async def _boot_sync() -> None:
        try:
            await _sync_control_centre(
                app.bot,
                history,
                feedback,
                int(trigger_chat_raw) if trigger_chat_raw else None,
            )
        except Exception:
            log.exception("boot control-centre sync failed")

    asyncio.create_task(_boot_sync())

    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()

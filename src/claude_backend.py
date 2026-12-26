"""Claude backend: runs a turn via the Claude Agent SDK + bundled CLI.

Streams the per-chat transcript to Claude with a caller-supplied
`mcp_servers` dict attached; the SDK handles the tool-call loop and returns
a final text via ResultMessage.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

import fast_path
from prompt import render_transcript

log = logging.getLogger(__name__)

# Watchdog: abort a turn only after this long with NO stream activity at all.
# It must clear the longest *legitimate* silent gap. Partial messages (enabled
# below) keep it fed through long reasoning, so this only needs to cover a
# single long tool call that emits nothing until it returns — a multi-minute
# `flyctl deploy`, browser automation, or deep web research. 90s killed those
# healthy turns ("produced no output for 90s — aborting"); 300s does not, while
# still reaping a genuinely stuck subprocess. Override via env if needed.
IDLE_TIMEOUT_SECONDS = int(os.environ.get("AGENT_IDLE_TIMEOUT_SECONDS", "300"))

# While a tool call is in flight the model is legitimately silent until the
# tool returns, so the idle window stretches to cover the tool's own limit
# (Bash caps at 600s). 2026-12-25: a turn fixed the ChatGPT sign-in, then ran
# a ~6-min Beeper fetch with a 600s Bash timeout; the 300s watchdog killed the
# turn mid-tool and Damon got "internal error" instead of the finished reply.
TOOL_IDLE_TIMEOUT_SECONDS = int(
    os.environ.get("AGENT_TOOL_IDLE_TIMEOUT_SECONDS", "660")
)


def idle_timeout(tools_in_flight: int) -> int:
    """Seconds to wait for the next stream message."""
    if tools_in_flight > 0:
        return max(IDLE_TIMEOUT_SECONDS, TOOL_IDLE_TIMEOUT_SECONDS)
    return IDLE_TIMEOUT_SECONDS

# Starting the CLI and handing it the prompt must also be bounded, not just
# reading the response. IDLE_TIMEOUT_SECONDS only wraps `stream.__anext__()`,
# so every await before the first stream event used to be unbounded — and the
# prompt is now written to the child's stdin, where a payload larger than the
# 64KB pipe buffer blocks until the CLI drains it. The SDK's own write has no
# timeout, so a child that never reads stdin wedges the turn forever.
#
# Forever is the worst possible failure here: the turn never completes, so it
# never replies, never errors, and is never marked handled — the user sees
# silence and the backlog only flushes when the process restarts. A bound
# turns that into an ordinary failed turn, which the caller already reports.
STARTUP_TIMEOUT_SECONDS = int(os.environ.get("AGENT_STARTUP_TIMEOUT_SECONDS", "120"))
# After an answer, how long to wait for a turn started by a late message.
STEER_GRACE_SECONDS = 3

# Largest single NDJSON message the SDK will accept from the CLI. The SDK's
# default is 1MB, which ONE tool_result can exceed — a Read on a ~700KB JPEG
# comes back as ~1MB of base64 — and the SDK then raises
# SDKJSONDecodeError("JSON message exceeded maximum buffer size ..."), which
# kills the whole turn ("I hit an internal error on that turn"). 2026-09-11:
# three consecutive turns in the storage topic died exactly this way while
# inspecting full-res box photos. 32MB comfortably covers any image/file read.
MAX_BUFFER_BYTES = int(
    os.environ.get("AGENT_MAX_BUFFER_BYTES", str(32 * 1024 * 1024))
)


async def _allow_all(*_args, **_kwargs) -> PermissionResultAllow:
    return PermissionResultAllow()


async def run(
    messages: list[dict],
    *,
    system_prompt: str,
    model: str,
    mcp_servers: dict,
    max_turns: int = 40,
    on_tool_use: Callable[[str, dict], Awaitable[None]] | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
    on_tool_result: Callable[[str, str], Awaitable[None]] | None = None,
    on_steerable: Callable[..., Awaitable[None]] | None = None,
    effort: str | None = None,
) -> str:
    # Effort is per-turn, not per-deploy: a conversational no-op ("hi",
    # "thanks") gets the fast budget so short exchanges feel like a chat
    # instead of a batch job, everything else keeps the full budget. See
    # fast_path for why this is an explicit allowlist and not a heuristic.
    turn_effort = effort or fast_path.effort_for(messages)
    if turn_effort != fast_path.NORMAL_EFFORT:
        log.info("fast-path turn: effort=%s", turn_effort)
    # Do not pass the full Iris prompt as Claude Code's --system-prompt CLI
    # argument. Memory alone can exceed 120KB; combined with the process
    # environment this can cross Linux ARG_MAX and fail before Claude starts
    # with ``OSError: [Errno 7] Argument list too long``. The SDK sends query
    # content over stdin, so put the large prompt there and keep the actual
    # CLI argument deliberately tiny.
    options = ClaudeAgentOptions(
        system_prompt="You are Iris. Follow the complete instructions supplied in the user payload.",
        model=model,
        mcp_servers=mcp_servers,
        allowed_tools=["mcp__composio__*", "WebFetch", "WebSearch", "Bash"],
        can_use_tool=_allow_all,
        setting_sources=[],
        max_turns=max_turns,
        # Opus 4.7+ rejects the legacy `enabled` thinking config; it requires
        # `adaptive` + a top-level `effort` knob.
        thinking={"type": "adaptive"},
        effort=turn_effort,
        # Drip StreamEvent heartbeats during long reasoning/generation so the
        # idle watchdog isn't tripped mid-thought (xhigh effort can spend
        # minutes on a single block before it's delivered as a complete
        # message). StreamEvents aren't AssistantMessages, so the receive loop
        # below ignores them as pure heartbeats — no duplicate streamed text.
        include_partial_messages=True,
        # See MAX_BUFFER_BYTES: the 1MB SDK default aborts a turn on any
        # large tool_result (image reads).
        max_buffer_size=MAX_BUFFER_BYTES,
        stderr=lambda line: log.error("claude stderr: %s", line),
    )

    prompt = (
        f"<iris_system_prompt>\n{system_prompt}\n</iris_system_prompt>\n\n"
        f"{render_transcript(messages)}"
    )
    async with ClaudeSDKClient(options=options) as client:
        try:
            async with asyncio.timeout(STARTUP_TIMEOUT_SECONDS):
                await client.query(prompt)
        except (TimeoutError, asyncio.TimeoutError):
            raise RuntimeError(
                f"claude did not accept the {len(prompt)}-char prompt within "
                f"{STARTUP_TIMEOUT_SECONDS}s — the CLI is not draining stdin"
            )
        # The session is open and has accepted the prompt, so a message that
        # arrives now can be sent straight into it as another user turn —
        # which is what steering is.
        unsettled = 0  # messages sent since the last result
        finished = False
        replies: list[str] = []

        def finish() -> str:
            # Set before anything can await: from here a new message must be
            # refused so the caller handles it, not accepted and lost.
            nonlocal finished
            finished = True
            return "\n\n".join(replies) or "(no response)"

        if on_steerable is not None:
            async def _send(text: str) -> bool:
                nonlocal unsettled
                if finished:
                    return False
                unsettled += 1
                try:
                    await client.query(text)
                except Exception:
                    log.exception("could not steer the running claude session")
                    return False
                return True

            try:
                await on_steerable(_send)
            except Exception:
                log.exception("on_steerable callback failed")

        stream = client.receive_messages().__aiter__()
        in_flight: set[str] = set()
        settling = False
        upcoming: asyncio.Future | None = None
        while True:
            window = STEER_GRACE_SECONDS if settling else idle_timeout(len(in_flight))
            if upcoming is None:
                upcoming = asyncio.ensure_future(stream.__anext__())
            try:
                # Unlike wait_for, a timeout here leaves the read running, so
                # nothing is dropped if we go round again.
                await asyncio.wait({upcoming}, timeout=window)
            except asyncio.CancelledError:
                upcoming.cancel()
                raise
            if upcoming.done():
                try:
                    msg = upcoming.result()
                except StopAsyncIteration:
                    break
                upcoming = None
                if isinstance(msg, (AssistantMessage, StreamEvent)) or (
                    isinstance(msg, SystemMessage) and msg.subtype == "init"
                ):
                    settling = False
            elif settling and unsettled:
                unsettled = 0
                continue
            else:
                upcoming.cancel()
                if settling:
                    return finish()
                raise RuntimeError(
                    f"claude produced no output for {window}s — aborting"
                    + (f" ({len(in_flight)} tool call(s) still running)" if in_flight else "")
                )
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, TextBlock):
                        log.info("[claude text] %s", block.text)
                        if on_text:
                            await on_text(block.text)
                    elif isinstance(block, ThinkingBlock):
                        log.info("[claude thinking] %s", block.thinking)
                        if on_thinking:
                            await on_thinking(block.thinking)
                    elif isinstance(block, ToolUseBlock):
                        log.info("[claude tool_use] %s input=%s", block.name, block.input)
                        in_flight.add(block.id)
                        if on_tool_use:
                            await on_tool_use(block.name, dict(block.input or {}))
            elif isinstance(msg, UserMessage):
                for block in msg.content if isinstance(msg.content, list) else []:
                    if isinstance(block, ToolResultBlock):
                        in_flight.discard(block.tool_use_id)
                        content_str = str(block.content)
                        log.info("[claude tool_result] %s: %s", block.tool_use_id, content_str[:500])
                        if on_tool_result:
                            await on_tool_result(block.tool_use_id, content_str)
            elif isinstance(msg, ResultMessage):
                # subtype/is_error distinguish a genuine reply from an
                # SDK-level abort (including a usage-policy block, which comes
                # back as an error result rather than text) — without them a
                # refusal is indistinguishable from a quiet turn in the logs.
                log.info(
                    "[claude result] num_turns=%s stop_reason=%s subtype=%s "
                    "is_error=%s text=%s",
                    msg.num_turns,
                    msg.stop_reason,
                    getattr(msg, "subtype", None),
                    getattr(msg, "is_error", None),
                    (msg.result or "")[:500],
                )
                if msg.result:
                    replies.append(msg.result)
                if not unsettled:
                    return finish()
                # A message that lands after the last tool call is not folded
                # into this answer: the CLI starts another turn for it at once.
                # Returning now would close the session and lose it, so wait
                # briefly to see whether that turn starts.
                unsettled = 0
                settling = True
        return finish()

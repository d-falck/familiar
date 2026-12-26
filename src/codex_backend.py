"""Codex backend: runs a turn by shelling out to `codex exec --json`.

Mirrors the Claude backend's interface (same callbacks, same return: the
final assistant text). Codex reads MCP servers from a per-run config.toml
in a temp CODEX_HOME, streams newline-delimited JSON events on stdout, and
writes its final message to a file via --output-last-message.

Auth: ChatGPT subscription only.

Parity with the Claude backend (checked live, codex-cli 0.179):
  * photos: `[attached image: <path>]` markers in recent messages are passed
    as `-i <path>` (Codex has no Read tool, so a bare path is invisible to it).
  * web search: `web_search = "live"` in the per-run config.toml.
  * cancellation: an interrupted turn (INTERRUPT_ON_SEND) kills the codex
    subprocess; otherwise it keeps running --yolo after the turn is dropped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from prompt import render_transcript

log = logging.getLogger(__name__)

# See claude_backend for rationale: must clear the longest legitimate silent
# gap (a single multi-minute tool call), not just normal token latency.
IDLE_TIMEOUT_SECONDS = int(os.environ.get("AGENT_IDLE_TIMEOUT_SECONDS", "300"))
# A running tool is legitimately silent until it returns; give it the tool's
# own limit (shell commands cap around 600s) rather than the bare idle window.
TOOL_IDLE_TIMEOUT_SECONDS = int(
    os.environ.get("AGENT_TOOL_IDLE_TIMEOUT_SECONDS", "660")
)


def _idle_timeout(tools_in_flight: int) -> int:
    if tools_in_flight > 0:
        return max(IDLE_TIMEOUT_SECONDS, TOOL_IDLE_TIMEOUT_SECONDS)
    return IDLE_TIMEOUT_SECONDS

# Writing the prompt to the child's stdin is not covered by IDLE_TIMEOUT,
# which only wraps readline. The prompt carries the whole system prompt and
# memory (168KB in prod), far past the 64KB pipe buffer, so if the CLI never
# drains stdin the write blocks for good and the chat goes silent with no
# error. Bound it: a wedged handoff must fail loudly instead.
STARTUP_TIMEOUT_SECONDS = int(os.environ.get("AGENT_STARTUP_TIMEOUT_SECONDS", "120"))

# Each run unpacks Codex's helper binaries into its own CODEX_HOME, ~110MB,
# on the data volume (Codex will not create them under /tmp). The directory
# is removed when the run unwinds, so every hung or killed turn leaves one
# behind. Thirty of them filled the volume in production, which silenced her
# for three days: a full volume stops the history write that marks an update
# handled, so turns neither complete nor fail.
STALE_HOME_AGE_SECONDS = int(os.environ.get("CODEX_HOME_MAX_AGE_SECONDS", "21600"))

# A turn needs room for a fresh CODEX_HOME plus history and attachment
# writes. Below this, say so rather than wedge.
MIN_FREE_MB = int(os.environ.get("AGENT_MIN_FREE_MB", "250"))


def _home_base() -> str:
    return os.environ.get("CODEX_HOME_BASE") or tempfile.gettempdir()


def sweep_stale_homes(max_age_seconds: int = STALE_HOME_AGE_SECONDS) -> int:
    """Delete CODEX_HOME dirs left behind by turns that never unwound.

    Only directories older than max_age_seconds go, so a live turn's own
    home is never taken out from under it. Returns how many were removed.
    """
    base = Path(_home_base())
    cutoff = time.time() - max_age_seconds
    removed = 0
    for home in base.glob("codex-home-*"):
        if not home.is_dir():
            continue
        try:
            if home.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(home, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    if removed:
        log.info("swept %d stale codex home(s)", removed)
    return removed


def free_mb(path: str | None = None) -> int:
    usage = shutil.disk_usage(path or _home_base())
    return usage.free // (1024 * 1024)


_IMAGE_MARKER_RE = re.compile(r"\[attached image: ([^\]\n]+)\]")
# Only look at the tail of the transcript: older photos were already dealt with.
_IMAGE_SCAN_MESSAGES = 6
_MAX_IMAGES = 4


def _recent_image_paths(messages: list[dict]) -> list[str]:
    """Existing image files referenced by the newest messages, oldest first."""
    found: list[str] = []
    for msg in messages[-_IMAGE_SCAN_MESSAGES:]:
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        for match in _IMAGE_MARKER_RE.finditer(content):
            path = match.group(1).strip()
            if path not in found and Path(path).is_file():
                found.append(path)
    return found[-_MAX_IMAGES:]


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _write_codex_home(mcp_servers: dict, persistent_home: Path | None = None) -> str:
    """Write a throwaway CODEX_HOME/config.toml wiring up the MCP servers as
    remote streamable-HTTP servers with their auth headers. Returns the dir.
    """
    # Codex refuses to create its helper binaries under a temp dir, so keep
    # CODEX_HOME on a real volume (CODEX_HOME_BASE=/data in prod).
    base = os.environ.get("CODEX_HOME_BASE") or tempfile.gettempdir()
    Path(base).mkdir(parents=True, exist_ok=True)
    home = tempfile.mkdtemp(prefix="codex-home-", dir=base)
    # Top-level keys must precede any [table]. Live web search replaces the
    # WebSearch tool the Claude backend has.
    lines: list[str] = ['web_search = "live"', ""]
    for name, spec in mcp_servers.items():
        url = spec.get("url")
        if not url:
            continue
        lines.append(f"[mcp_servers.{name}]")
        lines.append(f"url = {_toml_str(url)}")
        headers = spec.get("headers") or {}
        if headers:
            pairs = ", ".join(f"{_toml_str(k)} = {_toml_str(v)}" for k, v in headers.items())
            lines.append(f"http_headers = {{ {pairs} }}")
        lines.append("")
    config_home = persistent_home or Path(home)
    with tempfile.NamedTemporaryFile(mode="w", dir=config_home, delete=False) as config:
        config.write("\n".join(lines))
    Path(config.name).replace(config_home / "config.toml")
    return home


_TOOL_ITEM_TYPES = {"command_execution", "mcp_tool_call"}


def _track_tool(event: dict, in_flight: set) -> None:
    """Keep the set of running tool items current, so the idle watchdog can
    give a long command its full time instead of killing the turn mid-tool."""
    item = event.get("item") or {}
    if item.get("type") not in _TOOL_ITEM_TYPES:
        return
    key = str(item.get("id") or id(item))
    if event.get("type") == "item.started":
        in_flight.add(key)
    elif event.get("type") == "item.completed":
        in_flight.discard(key)


# `codex queue --thread <id> --message <text>` puts a message into a session
# that is already running, which is how a new instruction reaches a turn in
# flight instead of cancelling it. The id arrives in the event stream; its
# exact key has moved between Codex versions, so look in the obvious places
# rather than pinning one.
_THREAD_ID_KEYS = ("thread_id", "session_id", "conversation_id", "threadId", "sessionId")


def _extract_thread_id(event: dict) -> str | None:
    for key in _THREAD_ID_KEYS:
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    for nested in (event.get("thread"), event.get("session"), event.get("item")):
        if isinstance(nested, dict):
            for key in ("id", *_THREAD_ID_KEYS):
                value = nested.get(key)
                if isinstance(value, str) and value:
                    return value
    return None


async def steer(thread_id: str, message: str, *, timeout: float = 20.0) -> bool:
    """Deliver a message into a running Codex session. True if it landed.

    False means the caller must fall back: the session may have finished, or
    this Codex build may not accept the queue. Never raises.
    """
    if not thread_id or not message:
        return False
    login_home = Path(os.environ.get("CODEX_CHATGPT_HOME", "/data/iris-codex-login"))
    env = {**os.environ}
    if (login_home / "auth.json").is_file():
        env["CODEX_HOME"] = str(login_home)
        env.pop("CODEX_API_KEY", None)
        env.pop("OPENAI_API_KEY", None)
    elif os.environ.get("OPENAI_API_KEY"):
        env["CODEX_API_KEY"] = os.environ["OPENAI_API_KEY"]
    try:
        proc = await asyncio.create_subprocess_exec(
            "codex", "queue", "--thread", thread_id, "--message", message,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
    except OSError:
        log.exception("could not start codex queue")
        return False
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError):
        proc.kill()
        log.warning("codex queue timed out after %ss", timeout)
        return False
    if proc.returncode != 0:
        log.info("codex queue refused the message (exit %s)", proc.returncode)
        return False
    return True


async def _dispatch_event(
    event: dict,
    *,
    on_tool_use,
    on_text,
    on_thinking,
) -> None:
    etype = event.get("type")
    item = event.get("item") or {}
    itype = item.get("type")
    if etype == "item.started":
        if itype == "reasoning" and on_thinking:
            await on_thinking(item.get("text") or item.get("content") or "")
        elif itype == "command_execution" and on_tool_use:
            await on_tool_use("bash", {"command": item.get("command", "")})
        elif itype == "mcp_tool_call" and on_tool_use:
            name = item.get("tool") or item.get("name") or "mcp"
            await on_tool_use(name, dict(item.get("arguments") or {}))
    elif etype == "item.completed":
        if itype == "agent_message" and on_text:
            text = item.get("text") or item.get("content") or ""
            if text.strip():
                await on_text(text)
    elif etype == "error":
        log.error("codex error event: %s", event.get("message"))


async def run(
    messages: list[dict],
    *,
    system_prompt: str,
    model: str,
    mcp_servers: dict,
    workdir: str | None = None,
    max_turns: int = 40,
    on_tool_use: Callable[[str, dict], Awaitable[None]] | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
    on_tool_result: Callable[[str, str], Awaitable[None]] | None = None,
    on_steerable: Callable[..., Awaitable[None]] | None = None,
) -> str:
    sweep_stale_homes()
    available = free_mb()
    if available < MIN_FREE_MB:
        raise RuntimeError(
            f"only {available}MB free on {_home_base()} — not enough to run a "
            f"turn (needs {MIN_FREE_MB}MB). Free space on the volume or grow "
            f"it with `flyctl volumes extend`."
        )
    login_home = Path(os.environ.get("CODEX_CHATGPT_HOME", "/data/iris-codex-login"))
    try:
        auth = json.loads((login_home / "auth.json").read_text())
        if auth.get("auth_mode") != "chatgpt" or auth.get("OPENAI_API_KEY"):
            raise ValueError()
    except (OSError, ValueError, AttributeError) as exc:
        raise RuntimeError("ChatGPT login required") from exc
    codex_home = _write_codex_home(mcp_servers, login_home)
    final_file = Path(codex_home, "final.txt")
    full_prompt = f"{system_prompt}\n\n{render_transcript(messages)}"
    env = {**os.environ, "CODEX_HOME": str(login_home)}
    env.pop("CODEX_API_KEY", None)
    env.pop("OPENAI_API_KEY", None)
    try:
        return await _run_proc(
            full_prompt, model, final_file, workdir, env,
            images=_recent_image_paths(messages),
            on_tool_use=on_tool_use, on_text=on_text, on_thinking=on_thinking,
            on_steerable=on_steerable,
        )
    finally:
        shutil.rmtree(codex_home, ignore_errors=True)


async def _run_proc(
    full_prompt, model, final_file, workdir, env,
    *, images=(), on_tool_use, on_text, on_thinking, on_steerable=None,
) -> str:
    image_args: list[str] = []
    for image in images:
        image_args += ["-i", image]
    proc = await asyncio.create_subprocess_exec(
        "codex", "exec", "--json", "--yolo",
        *image_args,
        "-m", model,
        "--output-last-message", str(final_file),
        "-",
        cwd=workdir or None,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        # Each JSON line can contain an entire tool result, including
        # multiple copies of an email. asyncio defaults to 64 KiB.
        limit=32 * 1024 * 1024,
        env=env,
    )
    try:
        return await _drive_proc(
            proc, full_prompt, final_file,
            on_tool_use=on_tool_use, on_text=on_text, on_thinking=on_thinking,
            on_steerable=on_steerable,
        )
    except BaseException:
        # CancelledError (interrupt-on-send), the idle-timeout RuntimeError,
        # anything: never leave a --yolo agent running with nobody listening.
        if proc.returncode is None:
            proc.kill()
        raise


async def _drive_proc(
    proc, full_prompt, final_file,
    *, on_tool_use, on_text, on_thinking, on_steerable=None,
) -> str:
    # stderr is a pipe nobody read until the process exited. Codex can emit
    # more than the 64KB pipe buffer holds (MCP connection noise, warnings),
    # and once it fills, Codex blocks writing to it, stops producing stdout,
    # and only the idle timeout ends the turn five minutes later with a
    # misleading "no output" error. Drain it alongside stdout, keeping the
    # tail for the exit-code diagnosis below.
    stderr_chunks: list[bytes] = []

    async def _drain_stderr() -> None:
        while True:
            chunk = await proc.stderr.read(8192)
            if not chunk:
                break
            stderr_chunks.append(chunk)
            del stderr_chunks[:-64]

    stderr_task = asyncio.create_task(_drain_stderr())

    try:
        async with asyncio.timeout(STARTUP_TIMEOUT_SECONDS):
            proc.stdin.write(full_prompt.encode())
            await proc.stdin.drain()
            proc.stdin.close()
    except (TimeoutError, asyncio.TimeoutError):
        stderr_task.cancel()
        raise RuntimeError(
            f"codex did not accept the {len(full_prompt)}-char prompt within "
            f"{STARTUP_TIMEOUT_SECONDS}s — the CLI is not draining stdin"
        )

    last_text = ""
    reported_session = False

    async def _on_text(text: str) -> None:
        nonlocal last_text
        last_text = text
        if on_text:
            await on_text(text)

    in_flight: set[str] = set()
    while True:
        window = _idle_timeout(len(in_flight))
        try:
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=window)
        except ValueError as exc:
            raise RuntimeError("Codex JSON event exceeded the stream buffer") from exc
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError(
                f"codex produced no output for {window}s — aborting"
                + (f" ({len(in_flight)} tool call(s) still running)" if in_flight else "")
            )
        if not raw:
            break
        line = raw.decode(errors="replace").strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            log.info("[codex non-json] %s", line[:500])
            continue
        log.info("[codex event] %s", line[:500])
        if on_steerable is not None and not reported_session:
            thread_id = _extract_thread_id(event)
            if thread_id:
                reported_session = True

                async def _send(text: str, _tid: str = thread_id) -> bool:
                    return await steer(_tid, text)

                try:
                    await on_steerable(_send)
                except Exception:
                    log.exception("on_steerable callback failed")
        _track_tool(event, in_flight)
        await _dispatch_event(
            event, on_tool_use=on_tool_use, on_text=_on_text, on_thinking=on_thinking
        )

    await proc.wait()
    stderr_task.cancel()

    final = ""
    if final_file.exists():
        final = final_file.read_text().strip()
    reply = final or last_text

    if proc.returncode != 0:
        stderr = b"".join(stderr_chunks).decode(errors="replace").strip()
        log.error("codex exited %s: %s", proc.returncode, stderr[:2000])
        # A hard exit with nothing produced is almost always auth or billing
        # (this is how the last Codex attempt died: the account had no model
        # quota). Raising surfaces the real cause in the chat instead of the
        # generic "that turn produced no reply" fallback, which sent us
        # hunting through Fly logs.
        if not reply:
            detail = stderr.splitlines()[-1] if stderr else "no stderr"
            raise RuntimeError(f"codex exited {proc.returncode}: {detail[:500]}")

    return reply or "(no response)"

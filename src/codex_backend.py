"""Codex backend: runs a turn by shelling out to `codex exec --json`.

Mirrors the Claude backend's interface (same callbacks, same return: the
final assistant text). Codex reads MCP servers from a per-run config.toml
in a temp CODEX_HOME, streams newline-delimited JSON events on stdout, and
writes its final message to a file via --output-last-message.

Auth: uses OPENAI_API_KEY from the environment (no ChatGPT login present in
the container, so Codex falls back to the API key automatically).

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
from collections.abc import Awaitable, Callable
from pathlib import Path

from prompt import render_transcript

log = logging.getLogger(__name__)

# See claude_backend for rationale: must clear the longest legitimate silent
# gap (a single multi-minute tool call), not just normal token latency.
IDLE_TIMEOUT_SECONDS = int(os.environ.get("AGENT_IDLE_TIMEOUT_SECONDS", "300"))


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
) -> str:
    login_home = Path(os.environ.get("CODEX_CHATGPT_HOME", "/data/iris-codex-login"))
    subscription = (login_home / "auth.json").is_file()
    if not subscription and not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError(
            "AGENT_BACKEND=codex but OPENAI_API_KEY is unset — "
            "`fly secrets set OPENAI_API_KEY=sk-...`"
        )
    codex_home = _write_codex_home(mcp_servers, login_home if subscription else None)
    final_file = Path(codex_home, "final.txt")
    full_prompt = f"{system_prompt}\n\n{render_transcript(messages)}"

    # `codex exec` reads CODEX_API_KEY (its exec-only inline auth var) for
    # headless API-key auth; plain OPENAI_API_KEY is not picked up here.
    env = {**os.environ, "CODEX_HOME": codex_home}
    if subscription:
        env["CODEX_HOME"] = str(login_home)
        env.pop("CODEX_API_KEY", None)
        env.pop("OPENAI_API_KEY", None)
    else:
        env["CODEX_API_KEY"] = os.environ["OPENAI_API_KEY"]

    try:
        return await _run_proc(
            full_prompt, model, final_file, workdir, env,
            images=_recent_image_paths(messages),
            on_tool_use=on_tool_use, on_text=on_text, on_thinking=on_thinking,
        )
    finally:
        shutil.rmtree(codex_home, ignore_errors=True)


async def _run_proc(
    full_prompt, model, final_file, workdir, env,
    *, images=(), on_tool_use, on_text, on_thinking,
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
        env=env,
    )
    try:
        return await _drive_proc(
            proc, full_prompt, final_file,
            on_tool_use=on_tool_use, on_text=on_text, on_thinking=on_thinking,
        )
    except BaseException:
        # CancelledError (interrupt-on-send), the idle-timeout RuntimeError,
        # anything: never leave a --yolo agent running with nobody listening.
        if proc.returncode is None:
            proc.kill()
        raise


async def _drive_proc(
    proc, full_prompt, final_file,
    *, on_tool_use, on_text, on_thinking,
) -> str:
    proc.stdin.write(full_prompt.encode())
    await proc.stdin.drain()
    proc.stdin.close()

    last_text = ""

    async def _on_text(text: str) -> None:
        nonlocal last_text
        last_text = text
        if on_text:
            await on_text(text)

    while True:
        try:
            raw = await asyncio.wait_for(
                proc.stdout.readline(), timeout=IDLE_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError(
                f"codex produced no output for {IDLE_TIMEOUT_SECONDS}s — aborting"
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
        await _dispatch_event(
            event, on_tool_use=on_tool_use, on_text=_on_text, on_thinking=on_thinking
        )

    await proc.wait()

    final = ""
    if final_file.exists():
        final = final_file.read_text().strip()
    reply = final or last_text

    if proc.returncode != 0:
        stderr = (await proc.stderr.read()).decode(errors="replace").strip()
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

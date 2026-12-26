"""Backend-agnostic entry point. Builds the system prompt once, then routes
the turn to the Claude or Codex backend based on `backend`.

Callers (Telegram handler, webhook, scheduler) only ever import `respond`
from here; the backend choice is a deploy-time config flag.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable

import claude_backend
import codex_backend
from prompt import build_system_prompt

log = logging.getLogger(__name__)


def _claude_subscription_available() -> bool:
    """Only the flat-rate Claude sign-in counts. Never fall back onto a metered
    API key: running out of quota must not start costing money by itself."""
    return bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")) and not os.environ.get(
        "ANTHROPIC_API_KEY"
    )


async def respond(
    messages: list[dict],
    *,
    backend: str,
    model: str,
    mcp_servers: dict,
    memory_path: str,
    persona_path: str,
    history_path: str,
    self_repo_dir: str | None = None,
    self_deploy_cmd: str | None = None,
    workspace_chat_ids: list[int] | None = None,
    max_turns: int = 40,
    on_tool_use: Callable[[str, dict], Awaitable[None]] | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
    on_tool_result: Callable[[str, str], Awaitable[None]] | None = None,
    effort: str | None = None,
    on_steerable: Callable[..., Awaitable[None]] | None = None,
) -> str:
    def system_prompt(backend: str, model: str) -> str:
        return build_system_prompt(
            persona_path=persona_path,
            memory_path=memory_path,
            history_path=history_path,
            self_repo_dir=self_repo_dir,
            self_deploy_cmd=self_deploy_cmd,
            workspace_chat_ids=workspace_chat_ids,
            backend=backend,
            model=model,
        )

    callbacks = dict(
        on_tool_use=on_tool_use,
        on_text=on_text,
        on_thinking=on_thinking,
        on_tool_result=on_tool_result,
    )
    if backend == "codex":
        try:
            return await codex_backend.run(
                messages,
                system_prompt=system_prompt(backend, model),
                model=model,
                mcp_servers=mcp_servers,
                workdir=self_repo_dir,
                max_turns=max_turns,
                **callbacks,
            )
        except codex_backend.UsageLimitError as exc:
            # Once a tool has run, replaying the turn could repeat it.
            if exc.work_started or not _claude_subscription_available():
                raise
            model = os.environ.get("ANTHROPIC_MODEL", "claude-fable-5-1")
            log.warning("codex usage limit; answering this turn on claude")
    return await claude_backend.run(
        messages,
        system_prompt=system_prompt("claude", model),
        model=model,
        mcp_servers=mcp_servers,
        max_turns=max_turns,
        effort=effort,
        # Codex has no equivalent: `codex queue` reports success but a running
        # `codex exec` never reads the message, so it would be lost.
        on_steerable=on_steerable,
        **callbacks,
    )

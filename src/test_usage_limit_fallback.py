"""Running out of Codex quota must not take the chat down.

Codex exits 1 with an empty stderr and puts the reason on stdout, so this used
to surface as "I hit an internal error".
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent  # noqa: E402
import codex_backend  # noqa: E402

LIMIT = "You've hit your usage limit. Upgrade your plan or try again at 4:00 AM."
FAILED = {"type": "turn.failed", "error": {"message": LIMIT}}
TOOL = {"type": "item.started", "item": {"id": "1", "type": "mcp_tool_call"}}
NOTE = {"type": "item.completed", "item": {"id": "0", "type": "agent_message", "text": "Looking"}}


def drive(events, code=1):
    """Run the real driver against a real child process emitting `events`."""
    script = "import sys;sys.stdin.read();print(sys.argv[1]);sys.exit(int(sys.argv[2]))"

    async def go():
        with tempfile.TemporaryDirectory() as tmp:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", script, "\n".join(map(json.dumps, events)), str(code),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            return await codex_backend._drive_proc(
                proc, "hi", Path(tmp, "final.txt"),
                on_tool_use=None, on_text=None, on_thinking=None,
            )

    return asyncio.run(go())


class DriverTests(unittest.TestCase):
    def test_limit_is_recognised_from_stdout(self):
        with self.assertRaises(codex_backend.UsageLimitError) as caught:
            drive([FAILED])
        self.assertFalse(caught.exception.work_started)

    def test_a_tool_call_marks_work_started(self):
        with self.assertRaises(codex_backend.UsageLimitError) as caught:
            drive([TOOL, FAILED])
        self.assertTrue(caught.exception.work_started)

    def test_a_progress_note_is_not_returned_as_the_answer(self):
        with self.assertRaises(codex_backend.UsageLimitError):
            drive([NOTE, FAILED])

    def test_other_failures_carry_their_real_reason(self):
        with self.assertRaisesRegex(RuntimeError, "bad request xyz") as caught:
            drive([{"type": "error", "message": "bad request xyz"}])
        self.assertNotIsInstance(caught.exception, codex_backend.UsageLimitError)

    def test_success_is_unaffected(self):
        self.assertEqual(drive([NOTE], code=0), "Looking")

    def test_the_chat_message_names_the_limit(self):
        import bot
        exc = codex_backend.UsageLimitError(f"codex usage limit reached: {LIMIT}", work_started=True)
        self.assertIn("quota limit", bot._user_error_message(exc, "gpt-6.2-sol"))


class FallbackTests(unittest.TestCase):
    def respond(self, error, env):
        claude = mock.AsyncMock(return_value="from claude")
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(agent, "build_system_prompt", side_effect=lambda **k: k["backend"]), \
             mock.patch.object(agent.codex_backend, "run", mock.AsyncMock(side_effect=error)), \
             mock.patch.object(agent.claude_backend, "run", claude):
            result = asyncio.run(agent.respond(
                [], backend="codex", model="gpt", mcp_servers={}, memory_path="",
                persona_path="", history_path=""))
        return result, claude.call_args.kwargs

    ENV = {"CLAUDE_CODE_OAUTH_TOKEN": "t", "ANTHROPIC_MODEL": "claude-x"}

    def limit(self, started=False):
        return codex_backend.UsageLimitError("usage limit reached", work_started=started)

    def test_answers_on_claude(self):
        result, kwargs = self.respond(self.limit(), self.ENV)
        self.assertEqual(result, "from claude")
        self.assertEqual((kwargs["model"], kwargs["system_prompt"]), ("claude-x", "claude"))

    def test_never_replays_a_turn_that_already_acted(self):
        with self.assertRaises(codex_backend.UsageLimitError):
            self.respond(self.limit(started=True), self.ENV)

    def test_never_moves_onto_a_metered_key(self):
        for env in ({}, {**self.ENV, "ANTHROPIC_API_KEY": "k"}):
            with self.subTest(env=sorted(env)), self.assertRaises(codex_backend.UsageLimitError):
                self.respond(self.limit(), env)

    def test_other_errors_do_not_fall_back(self):
        with self.assertRaisesRegex(RuntimeError, "boom"):
            self.respond(RuntimeError("boom"), self.ENV)


if __name__ == "__main__":
    unittest.main()

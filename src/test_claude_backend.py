import asyncio
import unittest
from unittest.mock import patch

import claude_backend


class _EmptyStream:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _FakeClient:
    instance = None

    def __init__(self, options):
        self.options = options
        self.query_text = None
        _FakeClient.instance = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def query(self, text):
        self.query_text = text

    def receive_messages(self):
        return _EmptyStream()


class ClaudePromptTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_large_system_prompt_is_sent_over_stdin_not_process_args(self):
        large_prompt = "memory " * 40_000

        with (
            patch.object(claude_backend, "ClaudeSDKClient", _FakeClient),
            patch.object(claude_backend, "ClaudeAgentOptions", lambda **kwargs: kwargs),
        ):
            await claude_backend.run(
                [{"role": "user", "content": "hello"}],
                system_prompt=large_prompt,
                model="test-model",
                mcp_servers={},
            )

        client = _FakeClient.instance
        self.assertNotIn(large_prompt, client.options["system_prompt"])
        self.assertIn(large_prompt, client.query_text)
        self.assertIn("hello", client.query_text)


class _HangingClient(_FakeClient):
    """Stands in for a CLI that never drains stdin: the write never returns."""

    async def query(self, text):
        await asyncio.sleep(3600)


class StalledPromptHandoffTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_prompt_the_cli_never_accepts_fails_instead_of_hanging(self):
        # The regression this guards: the prompt handoff was unbounded, and
        # the idle watchdog only covers reading the response, so a child that
        # never read stdin left the turn waiting forever. A turn that never
        # finishes never replies and is never marked handled, so the user gets
        # silence and the backlog only flushes on restart. It must raise.
        with (
            patch.object(claude_backend, "ClaudeSDKClient", _HangingClient),
            patch.object(claude_backend, "ClaudeAgentOptions", lambda **kwargs: kwargs),
            patch.object(claude_backend, "STARTUP_TIMEOUT_SECONDS", 1),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                await asyncio.wait_for(
                    claude_backend.run(
                        [{"role": "user", "content": "hello"}],
                        system_prompt="x" * 100_000,
                        model="test-model",
                        mcp_servers={},
                    ),
                    timeout=20,
                )
        self.assertIn("not draining stdin", str(ctx.exception))


def _result(text):
    return claude_backend.ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
        num_turns=1, session_id="s", result=text,
    )


class _ScriptedClient(_FakeClient):
    """First query answers "first"; a later one starts its own turn."""

    answers_late = True

    def __init__(self, options):
        super().__init__(options)
        self.queue = asyncio.Queue()
        self.queries = 0

    async def query(self, text):
        self.queries += 1
        if self.queries > 1 and self.answers_late:
            await self.queue.put(claude_backend.SystemMessage(subtype="init", data={}))
            await self.queue.put(_result("second"))

    async def receive_messages(self):
        while True:
            yield await self.queue.get()


class LateMessageTest(unittest.IsolatedAsyncioTestCase):
    async def _run(self, client, send_late):
        captured = {}

        async def on_steerable(send):
            captured["send"] = send
            if send_late:
                # Accepted before the first answer is read, too late to be in it.
                await client.instance.queue.put(_result("first"))
                self.assertTrue(await send("one more thing"))
            else:
                await client.instance.queue.put(_result("first"))

        with (
            patch.object(claude_backend, "ClaudeSDKClient", client),
            patch.object(claude_backend, "ClaudeAgentOptions", lambda **kwargs: kwargs),
            patch.object(claude_backend, "STEER_GRACE_SECONDS", 0.1),
        ):
            reply = await asyncio.wait_for(
                claude_backend.run(
                    [{"role": "user", "content": "hello"}], system_prompt="x",
                    model="m", mcp_servers={}, on_steerable=on_steerable,
                ),
                timeout=5,
            )
        return reply, captured["send"]

    async def test_a_message_that_lands_after_the_answer_is_answered_too(self):
        reply, _ = await self._run(_ScriptedClient, send_late=True)
        self.assertEqual(reply, "first\n\nsecond")

    async def test_a_message_already_folded_in_does_not_hang_the_turn(self):
        class Folded(_ScriptedClient):
            answers_late = False

        reply, _ = await self._run(Folded, send_late=True)
        self.assertEqual(reply, "first")

    async def test_a_finished_session_refuses_messages(self):
        reply, send = await self._run(_ScriptedClient, send_late=False)
        self.assertEqual(reply, "first")
        self.assertFalse(await send("too late"))


if __name__ == "__main__":
    unittest.main()

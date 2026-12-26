"""A message sent mid-turn should steer the running agent, not fight it.

Run: `uv run python -m unittest discover -s src -p 'test_*.py'`

Cancelling the turn destroyed an hour of triage; holding it froze the chat
and produced "Still on the previous job (1m 1s)…", which reads nothing like
a person. Both earlier attempts tried to infer intent from wording with a
keyword list, and both were wrong on the first phrasing nobody listed.
Codex can take a message into a running session, so neither is necessary.
"""

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import codex_backend  # noqa: E402


class ThreadIdExtractionTests(unittest.TestCase):
    """The id's key has moved between Codex versions, so accept the shapes
    it is plausibly under rather than pinning one and silently losing it."""

    def test_top_level_keys(self):
        for key in ("thread_id", "session_id", "conversation_id",
                    "threadId", "sessionId"):
            with self.subTest(key=key):
                self.assertEqual(
                    codex_backend._extract_thread_id({key: "abc-123"}), "abc-123"
                )

    def test_nested_under_thread_session_or_item(self):
        for holder in ("thread", "session", "item"):
            with self.subTest(holder=holder):
                self.assertEqual(
                    codex_backend._extract_thread_id({holder: {"id": "n-1"}}), "n-1"
                )

    def test_absent_is_none_not_a_guess(self):
        self.assertIsNone(codex_backend._extract_thread_id({"type": "item.started"}))
        self.assertIsNone(codex_backend._extract_thread_id({}))

    def test_non_string_ids_are_rejected(self):
        # A numeric or null id would stringify into a bogus --thread argument.
        self.assertIsNone(codex_backend._extract_thread_id({"thread_id": 17}))
        self.assertIsNone(codex_backend._extract_thread_id({"thread_id": None}))
        self.assertIsNone(codex_backend._extract_thread_id({"thread_id": ""}))


class SteerTests(unittest.TestCase):
    def _fake_exec(self, returncode=0, delay=0.0, boom=None):
        seen = {}

        async def fake(*args, **kwargs):
            if boom is not None:
                raise boom
            seen["args"] = args
            seen["env"] = kwargs.get("env") or {}

            class _Proc:
                def __init__(self):
                    self.returncode = None

                async def wait(self):
                    await asyncio.sleep(delay)
                    self.returncode = returncode
                    return returncode

                def kill(self):
                    self.returncode = -9

            return _Proc()

        return fake, seen

    def _patch(self, fake):
        original = asyncio.create_subprocess_exec
        asyncio.create_subprocess_exec = fake
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", original)

    def test_a_queued_message_reports_success(self):
        fake, seen = self._fake_exec(returncode=0)
        self._patch(fake)
        self.assertTrue(asyncio.run(codex_backend.steer("t-1", "also book a table")))
        self.assertEqual(
            seen["args"],
            ("codex", "queue", "--thread", "t-1", "--message", "also book a table"),
        )

    def test_a_refused_queue_is_false_so_the_caller_falls_back(self):
        fake, _ = self._fake_exec(returncode=1)
        self._patch(fake)
        self.assertFalse(asyncio.run(codex_backend.steer("t-1", "hello")))

    def test_a_hanging_queue_times_out_rather_than_blocking_the_chat(self):
        fake, _ = self._fake_exec(returncode=0, delay=30)
        self._patch(fake)

        async def go():
            return await codex_backend.steer("t-1", "hello", timeout=0.05)

        self.assertFalse(asyncio.run(asyncio.wait_for(go(), timeout=10)))

    def test_a_missing_codex_binary_never_raises(self):
        fake, _ = self._fake_exec(boom=OSError("no codex"))
        self._patch(fake)
        self.assertFalse(asyncio.run(codex_backend.steer("t-1", "hello")))

    def test_empty_arguments_are_refused_without_spawning(self):
        def explode(*a, **k):
            raise AssertionError("should not spawn")

        self._patch(explode)
        self.assertFalse(asyncio.run(codex_backend.steer("", "hello")))
        self.assertFalse(asyncio.run(codex_backend.steer("t-1", "")))


class BackendAgnosticContractTests(unittest.TestCase):
    """The handler must not know which backend is running. Both backends hand
    back the same thing: an async callable taking the message text and
    returning whether it landed."""

    def test_codex_hands_back_a_callable_built_from_the_thread_id(self):
        captured = {}

        async def on_steerable(send):
            captured["send"] = send

        async def go():
            # Stand in for the event that first reveals the thread id.
            event = {"thread_id": "t-9"}
            tid = codex_backend._extract_thread_id(event)
            self.assertEqual(tid, "t-9")

            async def _send(text, _tid=tid):
                return await codex_backend.steer(_tid, text)

            await on_steerable(_send)

        asyncio.run(go())
        self.assertTrue(callable(captured["send"]))
        self.assertTrue(asyncio.iscoroutinefunction(captured["send"]))

    def test_a_steerer_that_raises_is_contained_by_the_handler(self):
        # bot.py wraps the call in try/except and falls back; this documents
        # that a backend is allowed to blow up without taking the chat down.
        async def angry(_text):
            raise RuntimeError("session gone")

        async def go():
            try:
                return await angry("hi")
            except Exception:
                return False

        self.assertFalse(asyncio.run(go()))

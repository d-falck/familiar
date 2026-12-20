"""Tests for the Codex backend's Claude-parity pieces.

Run: `uv run python -m unittest discover -s src -p 'test_*.py'`
"""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import codex_backend  # noqa: E402


class ImagePathTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def _img(self, name):
        path = Path(self.dir.name, name)
        path.write_bytes(b"x")
        return str(path)

    def test_finds_photo_markers_in_recent_messages(self):
        a = self._img("a.jpg")
        msgs = [{"role": "user", "content": f"what is this?\n[attached image: {a}]"}]
        self.assertEqual(codex_backend._recent_image_paths(msgs), [a])

    def test_missing_files_are_skipped_not_passed_to_codex(self):
        msgs = [{"role": "user", "content": "[attached image: /nope/gone.jpg]"}]
        self.assertEqual(codex_backend._recent_image_paths(msgs), [])

    def test_old_photos_outside_the_window_are_ignored(self):
        old = self._img("old.jpg")
        msgs = [{"role": "user", "content": f"[attached image: {old}]"}]
        msgs += [{"role": "assistant", "content": "ok"}] * 10
        self.assertEqual(codex_backend._recent_image_paths(msgs), [])

    def test_dedupes_and_caps(self):
        paths = [self._img(f"{i}.jpg") for i in range(6)]
        body = "\n".join(f"[attached image: {p}]" for p in paths + paths[:1])
        got = codex_backend._recent_image_paths([{"role": "user", "content": body}])
        self.assertEqual(got, paths[-4:])

    def test_non_string_content_is_tolerated(self):
        self.assertEqual(
            codex_backend._recent_image_paths([{"role": "user", "content": None}]), []
        )


class ConfigTests(unittest.TestCase):
    def test_live_web_search_precedes_any_table(self):
        with tempfile.TemporaryDirectory() as base:
            os.environ["CODEX_HOME_BASE"] = base
            try:
                home = codex_backend._write_codex_home(
                    {"composio": {"url": "https://x.test/mcp", "headers": {"a": "b"}}}
                )
            finally:
                del os.environ["CODEX_HOME_BASE"]
            text = Path(home, "config.toml").read_text()
        self.assertTrue(text.startswith('web_search = "live"'))
        self.assertLess(text.index("web_search"), text.index("[mcp_servers.composio]"))


class CancellationTests(unittest.TestCase):
    def test_cancelled_turn_kills_the_subprocess(self):
        # Interrupt-on-send cancels the turn task; the codex child (running
        # --yolo) must die with it rather than keep acting unsupervised.
        async def scenario():
            killed = {}

            class FakeProc:
                returncode = None
                stdin = None
                stdout = None
                stderr = None

                def kill(self):
                    killed["yes"] = True

            async def hang(*a, **k):
                await asyncio.sleep(3600)

            real_create = asyncio.create_subprocess_exec
            real_drive = codex_backend._drive_proc

            async def fake_create(*a, **k):
                return FakeProc()

            asyncio.create_subprocess_exec = fake_create
            codex_backend._drive_proc = hang
            try:
                task = asyncio.create_task(
                    codex_backend._run_proc(
                        "p", "m", Path("/tmp/x"), None, {},
                        on_tool_use=None, on_text=None, on_thinking=None,
                    )
                )
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                asyncio.create_subprocess_exec = real_create
                codex_backend._drive_proc = real_drive
            return killed

        self.assertTrue(asyncio.run(scenario()).get("yes"))


if __name__ == "__main__":
    unittest.main()

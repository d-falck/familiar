"""Tests for the Codex backend's Claude-parity pieces.

Run: `uv run python -m unittest discover -s src -p 'test_*.py'`
"""

import asyncio
import os
import sys
import tempfile
import time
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


class StaleHomeSweepTests(unittest.TestCase):
    """The leak that filled the volume and silenced her for three days."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self._base = os.environ.get("CODEX_HOME_BASE")
        os.environ["CODEX_HOME_BASE"] = self.dir.name

        def restore():
            if self._base is None:
                os.environ.pop("CODEX_HOME_BASE", None)
            else:
                os.environ["CODEX_HOME_BASE"] = self._base

        self.addCleanup(restore)

    def _home(self, name, age_seconds):
        path = Path(self.dir.name, name)
        (path / "bin").mkdir(parents=True)
        (path / "bin" / "helper").write_bytes(b"x" * 1024)
        when = time.time() - age_seconds
        os.utime(path, (when, when))
        return path

    def test_homes_older_than_the_cutoff_are_removed(self):
        stale = self._home("codex-home-stale", 7 * 3600)
        self.assertEqual(codex_backend.sweep_stale_homes(), 1)
        self.assertFalse(stale.exists())

    def test_a_live_turns_home_is_never_swept(self):
        live = self._home("codex-home-live", 30)
        self.assertEqual(codex_backend.sweep_stale_homes(), 0)
        self.assertTrue(live.exists())

    def test_nothing_else_on_the_volume_is_touched(self):
        history = Path(self.dir.name, "history.sqlite")
        history.write_bytes(b"data")
        memory = Path(self.dir.name, "memory.md")
        memory.write_text("remember")
        self._home("codex-home-stale", 7 * 3600)
        codex_backend.sweep_stale_homes()
        self.assertTrue(history.exists())
        self.assertTrue(memory.exists())

    def test_an_empty_volume_sweeps_cleanly(self):
        self.assertEqual(codex_backend.sweep_stale_homes(), 0)


class FreeSpaceTests(unittest.TestCase):
    """A full volume must say so, not wedge. When /data filled, the history
    write that marks an update handled failed, so turns neither finished nor
    errored and the chat went silent with a healthy process."""

    def test_a_full_volume_fails_the_turn_with_a_readable_reason(self):
        original = codex_backend.free_mb
        codex_backend.free_mb = lambda path=None: 3
        self.addCleanup(setattr, codex_backend, "free_mb", original)
        with self.assertRaises(RuntimeError) as caught:
            asyncio.run(
                codex_backend.run(
                    [{"role": "user", "content": "hi"}],
                    system_prompt="s",
                    model="gpt-6.2-sol",
                    mcp_servers={},
                )
            )
        message = str(caught.exception)
        self.assertIn("3MB free", message)
        self.assertIn("volumes extend", message)

    def test_free_mb_reports_a_real_number(self):
        self.assertGreater(codex_backend.free_mb(tempfile.gettempdir()), 0)


class StalledPromptHandoffTest(unittest.TestCase):
    """The prompt is ~170KB, far past the 64KB pipe buffer, and the write was
    covered by no timeout: a CLI that never drains stdin hung the turn for
    good."""

    def test_a_cli_that_never_drains_stdin_fails_instead_of_hanging(self):
        class _Stdin:
            def write(self, data):
                self.data = data

            async def drain(self):
                await asyncio.sleep(3600)

            def close(self):
                pass

        class _Stderr:
            async def read(self, _n):
                return b""

        class _Proc:
            returncode = None
            stdin = _Stdin()
            stderr = _Stderr()

            def kill(self):
                self.returncode = -9

        proc = _Proc()

        original = codex_backend.STARTUP_TIMEOUT_SECONDS
        codex_backend.STARTUP_TIMEOUT_SECONDS = 1
        self.addCleanup(
            setattr, codex_backend, "STARTUP_TIMEOUT_SECONDS", original
        )

        async def go():
            with self.assertRaises(RuntimeError) as caught:
                await codex_backend._drive_proc(
                    proc,
                    "x" * 200_000,
                    Path(tempfile.gettempdir(), "nope-final.txt"),
                    on_tool_use=None,
                    on_text=None,
                    on_thinking=None,
                )
            self.assertIn("not draining stdin", str(caught.exception))

        asyncio.run(asyncio.wait_for(go(), timeout=20))


class SignInFallbackTests(unittest.TestCase):
    """A ChatGPT sign-in can die while its auth.json sits there looking fine.
    That happened on 20 December and, because the subscription branch pops the
    API key, nothing was left behind it: every turn failed for five days."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        login = Path(self.dir.name, "login")
        login.mkdir()
        (login / "auth.json").write_text("{}")
        self._saved = {
            k: os.environ.get(k)
            for k in ("CODEX_CHATGPT_HOME", "CODEX_HOME_BASE", "OPENAI_API_KEY")
        }
        os.environ["CODEX_CHATGPT_HOME"] = str(login)
        os.environ["CODEX_HOME_BASE"] = self.dir.name
        os.environ["OPENAI_API_KEY"] = "sk-test"

        def restore():
            for key, value in self._saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore)

    def _patch_run_proc(self, behaviour):
        original = codex_backend._run_proc
        codex_backend._run_proc = behaviour
        self.addCleanup(setattr, codex_backend, "_run_proc", original)

    def _go(self):
        return asyncio.run(
            codex_backend.run(
                [{"role": "user", "content": "hi"}],
                system_prompt="s",
                model="gpt-6.2-sol",
                mcp_servers={"notion": {"url": "https://mcp.example/notion"}},
            )
        )

    def test_a_dead_sign_in_falls_back_to_the_api_key(self):
        calls = []

        async def behaviour(prompt, model, final_file, workdir, env, **kw):
            calls.append(env)
            if len(calls) == 1:
                raise RuntimeError("codex exited 1: no stderr")
            return "ok"

        self._patch_run_proc(behaviour)
        self.assertEqual(self._go(), "ok")
        self.assertEqual(len(calls), 2)
        # First attempt uses the sign-in with no key; the retry uses the key.
        self.assertNotIn("CODEX_API_KEY", calls[0])
        self.assertEqual(calls[1]["CODEX_API_KEY"], "sk-test")

    def test_the_fallback_still_has_her_mcp_tools_configured(self):
        homes = []

        async def behaviour(prompt, model, final_file, workdir, env, **kw):
            homes.append(env["CODEX_HOME"])
            if len(homes) == 1:
                raise RuntimeError("codex exited 1: no stderr")
            config = Path(env["CODEX_HOME"], "config.toml").read_text()
            self.assertIn("mcp_servers.notion", config)
            return "ok"

        self._patch_run_proc(behaviour)
        self.assertEqual(self._go(), "ok")

    def test_an_interrupted_turn_is_not_retried(self):
        calls = []

        async def behaviour(prompt, model, final_file, workdir, env, **kw):
            calls.append(env)
            raise asyncio.CancelledError()

        self._patch_run_proc(behaviour)
        with self.assertRaises(asyncio.CancelledError):
            self._go()
        self.assertEqual(len(calls), 1)

    def test_without_an_api_key_the_original_failure_is_raised(self):
        os.environ.pop("OPENAI_API_KEY")

        async def behaviour(prompt, model, final_file, workdir, env, **kw):
            raise RuntimeError("codex exited 1: no stderr")

        self._patch_run_proc(behaviour)
        with self.assertRaises(RuntimeError) as caught:
            self._go()
        self.assertIn("codex exited 1", str(caught.exception))

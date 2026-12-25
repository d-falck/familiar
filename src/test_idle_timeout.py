import unittest

import codex_backend


class IdleTimeoutTest(unittest.TestCase):
    def test_codex_window_stretches_while_tool_runs(self):
        self.assertEqual(codex_backend._idle_timeout(0), codex_backend.IDLE_TIMEOUT_SECONDS)
        self.assertGreaterEqual(codex_backend._idle_timeout(1), 600)

    def test_codex_tracks_started_and_completed_tools(self):
        s = set()
        codex_backend._track_tool({"type": "item.started", "item": {"id": "a", "type": "command_execution"}}, s)
        codex_backend._track_tool({"type": "item.started", "item": {"id": "r", "type": "reasoning"}}, s)
        self.assertEqual(s, {"a"})
        codex_backend._track_tool({"type": "item.completed", "item": {"id": "a", "type": "command_execution"}}, s)
        self.assertEqual(s, set())

    def test_claude_window_stretches_while_tool_runs(self):
        try:
            import claude_backend
        except ImportError:
            self.skipTest("claude_agent_sdk not installed")
        self.assertEqual(claude_backend.idle_timeout(0), claude_backend.IDLE_TIMEOUT_SECONDS)
        self.assertGreaterEqual(claude_backend.idle_timeout(2), 600)


if __name__ == "__main__":
    unittest.main()

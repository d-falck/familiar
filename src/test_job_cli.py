"""The CLI is how Iris starts long work from a conversation.

Run: `uv run python -m unittest discover -s src -p 'test_*.py'`
"""

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import job_cli  # noqa: E402
import job_store  # noqa: E402
from job_store import JobStore  # noqa: E402


class JobCliTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = str(Path(self.dir.name, "h.sqlite"))

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = job_cli.main(["--db", self.db, *argv])
        return code, out.getvalue().strip()

    def test_start_queues_a_job(self):
        code, out = self.run_cli("start", "--kind", "sweep", "--chat", "42",
                                 "--prompt", "sweep beeper")
        self.assertEqual(code, 0)
        self.assertIn("queued job #1", out)
        self.assertEqual(len(JobStore(self.db).live(42, 0)), 1)

    def test_starting_the_same_kind_twice_does_not_start_a_second(self):
        self.run_cli("start", "--kind", "sweep", "--chat", "42", "--prompt", "a")
        code, out = self.run_cli("start", "--kind", "sweep", "--chat", "42", "--prompt", "b")
        self.assertEqual(code, 0)
        self.assertIn("already running", out)
        self.assertEqual(len(JobStore(self.db).live(42, 0)), 1)

    def test_status_reports_progress_without_touching_the_job(self):
        self.run_cli("start", "--kind", "sweep", "--chat", "42", "--prompt", "a")
        JobStore(self.db).claim()
        self.run_cli("progress", "--id", "1", "--text", "200/833 chats")
        code, out = self.run_cli("status", "--chat", "42")
        self.assertEqual(code, 0)
        self.assertIn("200/833 chats", out)

    def test_status_is_plain_when_idle(self):
        _, out = self.run_cli("status", "--chat", "42")
        self.assertEqual(out, "No jobs running.")

    def test_status_json_is_machine_readable(self):
        import json
        self.run_cli("start", "--kind", "sweep", "--chat", "42", "--prompt", "a")
        _, out = self.run_cli("status", "--chat", "42", "--json")
        self.assertEqual(json.loads(out)[0]["kind"], "sweep")

    def test_cancel_reports_success_then_failure(self):
        self.run_cli("start", "--kind", "sweep", "--chat", "42", "--prompt", "a")
        self.assertEqual(self.run_cli("cancel", "--id", "1")[0], 0)
        # A second cancel is a non-zero exit, so a script can tell.
        self.assertEqual(self.run_cli("cancel", "--id", "1")[0], 1)
        self.assertEqual(JobStore(self.db).get(1)["status"], job_store.CANCELLED)

    def test_threads_are_separate_conversations(self):
        self.run_cli("start", "--kind", "sweep", "--chat", "42",
                     "--thread", "357", "--prompt", "a")
        _, in_thread = self.run_cli("status", "--chat", "42", "--thread", "357")
        _, in_dm = self.run_cli("status", "--chat", "42")
        self.assertIn("sweep", in_thread)
        self.assertEqual(in_dm, "No jobs running.")

    def test_progress_records_a_cursor_for_resume(self):
        self.run_cli("start", "--kind", "sweep", "--chat", "42", "--prompt", "a")
        self.run_cli("progress", "--id", "1", "--text", "200/833", "--cursor", "chat-200")
        self.assertEqual(JobStore(self.db).get(1)["cursor"], "chat-200")

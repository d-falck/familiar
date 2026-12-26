"""The job table is what makes long work survivable across a restart.

Run: `uv run python -m unittest discover -s src -p 'test_*.py'`
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import job_store  # noqa: E402
from job_store import JobStore  # noqa: E402


class JobStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.jobs = JobStore(str(Path(self.dir.name, "h.sqlite")))

    def test_a_queued_job_can_be_claimed_once(self):
        job_id, created = self.jobs.enqueue("sweep", 42, 0, "sweep beeper")
        self.assertTrue(created)
        first = self.jobs.claim()
        self.assertEqual([j["id"] for j in first], [job_id])
        self.assertEqual(self.jobs.claim(), [], "a claimed job must not be claimed again")

    def test_asking_twice_returns_the_running_job_not_a_second_sweep(self):
        first, created_a = self.jobs.enqueue("sweep", 42, 0, "sweep beeper")
        second, created_b = self.jobs.enqueue("sweep", 42, 0, "sweep beeper again")
        self.assertTrue(created_a)
        self.assertFalse(created_b)
        self.assertEqual(first, second)

    def test_a_different_conversation_gets_its_own_job(self):
        a, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        b, _ = self.jobs.enqueue("sweep", 42, 357, "x")
        c, _ = self.jobs.enqueue("sweep", 99, 0, "x")
        self.assertEqual(len({a, b, c}), 3)

    def test_a_settled_job_no_longer_blocks_a_new_one(self):
        first, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        self.jobs.claim()
        self.jobs.finish(first, "done")
        second, created = self.jobs.enqueue("sweep", 42, 0, "x")
        self.assertTrue(created)
        self.assertNotEqual(first, second)

    def test_restart_requeues_a_running_job(self):
        job_id, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        self.jobs.claim()
        orphans = self.jobs.reclaim_orphans()
        self.assertEqual([o["id"] for o in orphans], [job_id])
        self.assertEqual(self.jobs.get(job_id)["status"], job_store.QUEUED)
        self.assertEqual([j["id"] for j in self.jobs.claim()], [job_id])

    def test_a_job_that_keeps_dying_is_eventually_given_up_on(self):
        job_id, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        for _ in range(job_store.MAX_ATTEMPTS):
            self.jobs.claim()
            self.jobs.reclaim_orphans()
        row = self.jobs.get(job_id)
        self.assertEqual(row["status"], job_store.FAILED)
        self.assertIn("gave up", row["error"])

    def test_reclaim_is_a_no_op_when_nothing_was_running(self):
        self.jobs.enqueue("sweep", 42, 0, "x")
        self.assertEqual(self.jobs.reclaim_orphans(), [])

    def test_progress_and_cursor_round_trip(self):
        job_id, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        self.jobs.set_progress(job_id, "200/833 chats", cursor="chat-200")
        row = self.jobs.get(job_id)
        self.assertEqual(row["progress"], "200/833 chats")
        self.assertEqual(row["cursor"], "chat-200")

    def test_progress_without_a_cursor_leaves_the_cursor_alone(self):
        job_id, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        self.jobs.set_progress(job_id, "a", cursor="keep-me")
        self.jobs.set_progress(job_id, "b")
        self.assertEqual(self.jobs.get(job_id)["cursor"], "keep-me")

    def test_cancel_settles_a_live_job_once(self):
        job_id, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        self.assertTrue(self.jobs.cancel(job_id))
        self.assertEqual(self.jobs.get(job_id)["status"], job_store.CANCELLED)
        self.assertFalse(self.jobs.cancel(job_id), "a settled job cannot be cancelled again")

    def test_cancel_does_not_resurrect_a_finished_job(self):
        job_id, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        self.jobs.claim()
        self.jobs.finish(job_id, "done")
        self.assertFalse(self.jobs.cancel(job_id))
        self.assertEqual(self.jobs.get(job_id)["status"], job_store.SUCCEEDED)

    def test_status_is_answerable_without_touching_the_job(self):
        job_id, _ = self.jobs.enqueue("sweep", 42, 0, "x")
        self.jobs.claim()
        self.jobs.set_progress(job_id, "200/833 chats")
        described = self.jobs.describe(42, 0)
        self.assertIn("sweep", described)
        self.assertIn("200/833 chats", described)

    def test_describe_is_plain_when_nothing_runs(self):
        self.assertEqual(self.jobs.describe(42, 0), "No jobs running.")

    def test_live_is_scoped_to_one_conversation(self):
        self.jobs.enqueue("sweep", 42, 0, "x")
        self.jobs.enqueue("sweep", 99, 0, "x")
        self.assertEqual(len(self.jobs.live(42, 0)), 1)
        self.assertEqual(len(self.jobs.live()), 2)

    def test_claim_respects_its_limit(self):
        for n in range(5):
            self.jobs.enqueue("sweep", 40 + n, 0, "x")
        self.assertEqual(len(self.jobs.claim(limit=2)), 2)

    def test_the_store_shares_the_conversation_database(self):
        # Same file as history, so a job and the message that started it
        # commit together rather than drifting apart.
        import history as history_mod

        path = str(Path(self.dir.name, "shared.sqlite"))
        hist = history_mod.History(path)
        jobs = JobStore(path)
        hist.add_user(42, "damon", "sweep beeper please")
        job_id, _ = jobs.enqueue("sweep", 42, 0, "sweep beeper please")
        self.assertEqual(jobs.get(job_id)["chat_id"], 42)
        self.assertEqual(len(hist.load_as_messages(42)), 1)

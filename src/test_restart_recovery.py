"""A restart must not swallow the message it landed on.

Run: `uv run python -m unittest discover -s src -p 'test_*.py'`

On 25 December a deploy restarted her a minute after two voice notes
arrived. The messages were in history, no reply was ever written, and
Telegram never redelivered them because the poll offset had already moved
past them. The chat simply went quiet, with nothing in the log to say so.
"""

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from history import History  # noqa: E402


class UnansweredSessionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.history = History(str(Path(self.dir.name, "h.sqlite")))

    def test_a_question_that_never_got_a_reply_is_found(self):
        self.history.add_user(42, "damon", "what do you mean by automation?")
        found = self.history.unanswered_sessions(time.time() - 60)
        self.assertEqual([(c, t) for c, t, _ in found], [(42, 0)])

    def test_an_answered_question_is_not_resurfaced(self):
        self.history.add_user(42, "damon", "what's on today?")
        self.history.add_assistant(42, "Nothing until 3pm.")
        self.assertEqual(self.history.unanswered_sessions(time.time() - 60), [])

    def test_an_old_conversation_is_never_spontaneously_revived(self):
        self.history.add_user(42, "damon", "something from last week")
        # Window starts in the future relative to the row: out of scope.
        self.assertEqual(self.history.unanswered_sessions(time.time() + 60), [])

    def test_threads_are_tracked_separately(self):
        self.history.add_user(42, "damon", "in the finance topic", thread_id=357)
        self.history.add_user(42, "damon", "in the DM")
        self.history.add_assistant(42, "answered the DM")
        found = self.history.unanswered_sessions(time.time() - 60)
        self.assertEqual([(c, t) for c, t, _ in found], [(42, 357)])

    def test_only_the_last_word_counts(self):
        # Answered, then he spoke again and the deploy hit: still stranded.
        self.history.add_user(42, "damon", "first")
        self.history.add_assistant(42, "replied")
        self.history.add_user(42, "damon", "second")
        found = self.history.unanswered_sessions(time.time() - 60)
        self.assertEqual([(c, t) for c, t, _ in found], [(42, 0)])

    def test_several_stranded_sessions_come_back_oldest_first(self):
        self.history.add_user(1, "damon", "a")
        self.history.add_user(2, "damon", "b")
        found = self.history.unanswered_sessions(time.time() - 60)
        self.assertEqual([c for c, _, _ in found], [1, 2])

    def test_an_empty_history_is_quiet(self):
        self.assertEqual(self.history.unanswered_sessions(time.time() - 60), [])

    def test_hourly_check_leaves_pending_chat_to_the_reply_handler(self):
        from bot import _scheduled_messages

        self.history.add_user(42, "Damon", "Where am I going?")
        self.history.add_assistant(42, "Holborn")
        self.history.add_user(42, "Damon", "Did you add the holds?")
        self.history.add_user(42, "Damon", "If not, why?")
        direct = self.history.load_as_messages(42)
        scheduled = _scheduled_messages(self.history, 42, "Check travel")
        self.assertEqual(scheduled[:-1], direct[:-1])
        self.assertIn("Check travel", scheduled[-1]["content"])
        self.assertEqual(self.history.load_as_messages(42), direct)

    def test_hourly_check_with_only_a_pending_question(self):
        from bot import _scheduled_messages

        self.history.add_user(42, "Damon", "Did you add the holds?")
        scheduled = _scheduled_messages(self.history, 42, "Check travel")
        self.assertEqual(len(scheduled), 1)
        self.assertIn("Check travel", scheduled[0]["content"])

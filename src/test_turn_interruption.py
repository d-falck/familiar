"""The turn model: which messages may destroy work in flight.

Run: `uv run python -m unittest discover -s src -p 'test_*.py'`

Interrupt-on-send treated every message as "scrap that and re-plan". That is
right for a correction and wrong for everything else: a 62-minute triage was
destroyed by the word "sup". Matching safe phrases instead cannot work — the
allowlist misses "yo", "?" and any new request, and whatever it misses kills
the job. These tests pin the inverted rule: only an explicit stop cancels.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot  # noqa: E402


class StopIntentTests(unittest.TestCase):
    def test_explicit_stops_are_recognised(self):
        for text in (
            "stop", "Stop", "STOP!", "/stop", "cancel", "cancel that",
            "abort", "wait", "wait!", "hold on", "hang on", "no wait",
            "scrap that", "forget it", "never mind", "nevermind",
            "belay that", "  stop  ",
        ):
            with self.subTest(text=text):
                self.assertTrue(bot._is_stop_request(text), text)

    def test_the_phrases_that_destroyed_an_hour_of_work_do_not_stop(self):
        # The live incident: "sup" cancelled a 62-minute triage.
        for text in (
            "sup", "yo", "?", "hi", "hello", "you alive?", "any updates",
            "how's it going", "status", "still working?", "ok",
        ):
            with self.subTest(text=text):
                self.assertFalse(bot._is_stop_request(text), text)

    def test_a_new_request_never_counts_as_a_stop(self):
        for text in (
            "book me a table for two on friday",
            "what's on my calendar tomorrow?",
            "draft a reply to Sarah",
            "add milk to the shopping list",
        ):
            with self.subTest(text=text):
                self.assertFalse(bot._is_stop_request(text), text)

    def test_a_word_merely_containing_a_stop_word_does_not_stop(self):
        # Substring matching here would be a disaster: these are ordinary asks.
        for text in (
            "stopwatch please",
            "waiting on the dentist, remind me",
            "cancellation policy for the flight?",
        ):
            with self.subTest(text=text):
                self.assertFalse(bot._is_stop_request(text), text)

    def test_stop_must_lead_the_message(self):
        # "don't stop" and "did it stop?" are not instructions to cancel.
        self.assertFalse(bot._is_stop_request("don't stop the triage"))
        self.assertFalse(bot._is_stop_request("did it stop?"))

    def test_empty_and_none_are_safe(self):
        self.assertFalse(bot._is_stop_request(""))
        self.assertFalse(bot._is_stop_request(None))


class WaitBudgetTests(unittest.TestCase):
    def test_a_wedged_turn_cannot_strand_the_chat_for_ever(self):
        self.assertGreater(bot.FOLLOWUP_WAIT_SECONDS, 0)
        self.assertLessEqual(bot.FOLLOWUP_WAIT_SECONDS, 3600)

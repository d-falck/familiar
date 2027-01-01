"""Exercise real admission, history and delivery with controlled model timings."""
import asyncio
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot


class FollowupDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.history = bot.History(str(root / "history.sqlite"))
        self.data = dict(
            history=self.history, cfg={"backend": "codex", "model": "sol"},
            session_locks={}, main_dm_chat_id=42, workspace_chat_ids=set(),
            attachments_dir=root, seen_update_ids=set(), seen_update_order=deque(),
            handled_update_ids=set(), handled_update_order=deque(),
            handled_updates_path=root / "handled.json",
            stream_intermediate_text=False,
        )
        self.context = SimpleNamespace(
            application=SimpleNamespace(bot_data=self.data),
            bot=SimpleNamespace(username="iris", set_message_reaction=AsyncMock(),
                                send_chat_action=AsyncMock()),
        )
        self.send = AsyncMock(return_value=True)
        self.respond = self.mock("respond")
        self.merge = self.mock("consolidate_reply")
        self.merge.return_value = "One combined reply"
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def mock(self, name):
        manager = patch.object(bot, name, AsyncMock())
        self.addCleanup(manager.stop)
        return manager.start()

    async def message(self, number, text, thread=0, reply_to=None):
        msg = SimpleNamespace(
            reply_to_message=reply_to,
            text=text, message_id=number, message_thread_id=thread,
            from_user=SimpleNamespace(username="damon"),
            photo=None, voice=None, document=None, reply_text=self.send,
        )
        update = SimpleNamespace(
            update_id=number, effective_message=msg,
            effective_chat=SimpleNamespace(id=42, type="private"),
        )
        await bot.on_message(update, self.context)

    async def start(self, text="Is the date settled?"):
        async def work(messages, **kwargs):
            self.started.set()
            await self.release.wait()
            return "Verified the hold and queued a review."

        self.respond.side_effect = work
        task = asyncio.create_task(self.message(1, text))
        await asyncio.wait_for(self.started.wait(), 2)
        return task

    async def test_reply_to_calendar_notification_during_expense_request(self):
        notification = "Added Meal out with Vivian? for Sun 03 Jan, around 18:00–23:00."
        target = SimpleNamespace(message_id=10, text=notification, caption=None,
                                 from_user=SimpleNamespace(username="iris"))
        self.history.add_assistant(42, notification)
        owner = await self.start("Put the bill on Splitwise")
        await self.message(2, "and why this time?", reply_to=target)
        self.release.set()
        await owner
        question = self.merge.await_args.args[2][0]
        self.assertIn(notification, question)
        self.assertTrue(question.endswith("and why this time?"))
        self.assertIn(question, self.history.load_as_messages(42)[-2]["content"])

    async def test_overlapping_followups_share_one_delivery(self):
        owner = await self.start()
        await self.message(2, "Use Sol for every exchange")
        await self.message(3, "Please make corrections yourself")
        await self.message(2, "Use Sol for every exchange")
        self.assertFalse(self.data["handled_update_ids"])
        self.release.set()
        await owner
        self.respond.assert_awaited_once()
        self.merge.assert_awaited_once_with(
            "damon: Is the date settled?", "Verified the hold and queued a review.",
            ["Use Sol for every exchange", "Please make corrections yourself"], model="sol",
        )
        self.send.assert_awaited_once()
        self.assertEqual(self.data["handled_update_ids"], {1, 2, 3})
        rows = self.history.load_as_messages(42)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]["content"], "One combined reply")

    async def test_new_work_and_arrival_during_consolidation(self):
        owner = await self.start()
        await self.message(2, "Check the trains too")
        self.respond.side_effect = None
        self.respond.return_value = "Hold verified. Review queued. Train at 9."

        async def decide(*args, **kwargs):
            if self.merge.await_count == 1:
                self.release.clear()
            self.started.set()
            await self.release.wait()
            return None

        self.started.clear()
        self.merge.side_effect = decide
        self.release.set()
        await self.started.wait()
        self.release.clear()
        await self.message(3, "What about the return journey?")
        self.release.set()
        await owner
        self.assertEqual(self.respond.await_count, 3)
        continuation = self.respond.await_args_list[1].args[0]
        self.assertEqual(continuation[-3]["content"], "Verified the hold and queued a review.")
        self.assertEqual(continuation[-2]["content"], "Check the trains too")
        self.assertIn("Check the trains too", self.merge.await_args.args[0])
        self.assertEqual(self.merge.await_args.args[2], ["What about the return journey?"])
        self.send.assert_awaited_once()

    async def test_steered_update_committed_only_after_delivery(self):
        self.data["cfg"]["backend"] = "claude"
        steer = AsyncMock(return_value=True)

        async def work(messages, **kwargs):
            await kwargs["on_steerable"](steer)
            self.started.set()
            await self.release.wait()
            return "Combined answer"

        self.respond.side_effect = work
        owner = asyncio.create_task(self.message(1, "Original"))
        await self.started.wait()
        await self.message(2, "Correction")
        self.assertFalse(self.data["handled_update_ids"])
        self.release.set()
        await owner
        steer.assert_awaited_once_with("Correction")
        self.merge.assert_not_awaited()
        self.send.assert_awaited_once()
        self.assertEqual(self.data["handled_update_ids"], {1, 2})

    async def test_failed_delivery_does_not_commit(self):
        owner = await self.start()
        await self.message(2, "Follow-up")
        self.send.return_value = None
        self.release.set()
        await owner
        self.assertFalse(self.data["handled_update_ids"])
        self.assertEqual(self.history.load_as_messages(42)[-1]["role"], "user")

    async def test_failed_continuation_keeps_completed_work(self):
        owner = await self.start()
        await self.message(2, "New work")
        self.merge.return_value = None
        self.respond.side_effect = RuntimeError("provider failed")
        self.release.set()
        await owner
        self.send.assert_awaited_once()
        self.assertIn("Verified the hold", self.history.load_as_messages(42)[-1]["content"])

    async def test_status_and_other_topic_do_not_interrupt(self):
        owner = await self.start()
        await self.message(2, "status")
        self.respond.side_effect = None
        self.respond.return_value = "Topic answer"
        await self.message(3, "Other topic", thread=5)
        self.assertFalse(owner.done())
        self.release.set()
        await owner
        self.assertEqual(self.send.await_count, 3)
        self.assertEqual(self.history.load_as_messages(42, 5)[-1]["content"], "Topic answer")
        self.merge.assert_not_awaited()

    async def test_stop_cancels_only_the_active_owner(self):
        owner = await self.start()
        await self.message(2, "Follow-up")
        self.respond.side_effect = None
        self.respond.return_value = "Stopped"
        await self.message(3, "/stop")
        await owner
        self.assertFalse(self.release.is_set())
        self.send.assert_awaited_once()
        self.assertEqual(self.data["handled_update_ids"], {1, 2, 3})

    async def test_arrival_during_send_starts_after_history_commit(self):
        self.respond.return_value = "Delivered"

        async def send(*args, **kwargs):
            self.started.set()
            await self.release.wait()
            return True

        self.send.side_effect = send
        owner = asyncio.create_task(self.message(1, "First"))
        await self.started.wait()
        next_turn = asyncio.create_task(self.message(2, "Second"))
        await asyncio.sleep(0)
        self.release.set()
        await asyncio.gather(owner, next_turn)
        self.assertEqual(self.send.await_count, 2)
        self.assertEqual(self.respond.await_args.args[0][-2]["content"], "Delivered")
        self.assertEqual(self.respond.await_args.args[0][-1]["content"], "damon: Second")

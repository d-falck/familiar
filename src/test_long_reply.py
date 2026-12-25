import unittest
from unittest.mock import AsyncMock, patch
from telegram.error import RetryAfter
from telegram_md import send_markdown


class LongReply(unittest.IsolatedAsyncioTestCase):
    @patch("telegram_md.asyncio.sleep", new_callable=AsyncMock)
    async def test_rate_limit_retries_only_rejected_part(self, sleep):
        send = AsyncMock(side_effect=[1, RetryAfter(12), 2])
        self.assertEqual(await send_markdown(send, "x" * 3900 + "tail"), 2)
        sleep.assert_awaited_once_with(12)
        self.assertEqual([c.args[0] for c in send.await_args_list], ["x" * 3900, "tail", "tail"])

    @patch("telegram_md.telegramify_markdown.markdownify", lambda s: s)
    async def test_tail(self):
        body = "paragraph\n" * 600 + "x" * 5000 + "END"
        send = AsyncMock(return_value=1)
        await send_markdown(send, body)
        parts = [c.args[0] for c in send.await_args_list]
        self.assertEqual("".join(parts), body)
        self.assertLessEqual(max(map(len, parts)), 3900)

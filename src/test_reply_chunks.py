import unittest
from unittest.mock import AsyncMock, patch
from telegram_md import send_markdown

class TestChunks(unittest.IsolatedAsyncioTestCase):
    async def test_no_lost_tail(self):
        send = AsyncMock()
        body = ("hi🌍" * 3000) + "\nend"
        with patch("telegram_md.telegramify_markdown.markdownify", return_value="x"*5000):
            await send_markdown(send, body)
        self.assertEqual("".join(c.args[0] for c in send.await_args_list), body)
        self.assertTrue(all(len(c.args[0].encode("utf-16-le")) <= 8192 for c in send.await_args_list))

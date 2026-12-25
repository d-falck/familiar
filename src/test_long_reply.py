import unittest
from unittest.mock import AsyncMock, patch
from telegram_md import send_markdown


class LongReply(unittest.IsolatedAsyncioTestCase):
    @patch("telegram_md.telegramify_markdown.markdownify", lambda s: s)
    async def test_tail(self):
        body = "paragraph\n" * 600 + "x" * 5000 + "END"
        send = AsyncMock(return_value=1)
        await send_markdown(send, body)
        parts = [c.args[0] for c in send.await_args_list]
        self.assertEqual("".join(parts), body)
        self.assertLessEqual(max(map(len, parts)), 3900)

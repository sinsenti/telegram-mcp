import asyncio
from unittest.mock import patch

from telethon.errors import FloodWaitError

from parallel_support import ParallelCase
from telegram_integration.application import Application


class ParallelPreviewTests(ParallelCase):
    async def test_flood_wait_during_another_clients_receipt_preparation(self):
        preparing, resume = asyncio.Event(), asyncio.Event()
        attempts = []
        now = [1000]

        async def send(group, message, text, topic, *, random_id, before_rpc):
            if group == 11 and not preparing.is_set():
                raise ConnectionError()
            if group == 10 and not preparing.is_set():
                preparing.set()
                await resume.wait()
            before_rpc()
            attempts.append((group, random_id))
            if group == 11 and now[0] == 1000:
                raise FloodWaitError(request=None, capture=15)
            return group + 500

        self.telegram.send_progress = send
        other = Application(self.root / 'db', self.root / 'tasks', self.telegram,
                            self.codex, self.catalog)
        self.addAsyncCleanup(other.close)
        with patch('time.time', lambda: now[0]):
            await self.admit(11)
            first = asyncio.create_task(self.admit(10))
            try:
                await asyncio.wait_for(preparing.wait(), 2)
                # Another client retries an earlier unsubmitted receipt.
                await other.handle(dict(action='monitor_refresh'))
            finally:
                resume.set()
                await first
            self.assertEqual([group for group, _ in attempts], [11])
            now[0] += 15
            await other.handle(dict(action='monitor_refresh'))
        self.assertEqual([group for group, _ in attempts], [11, 11, 10])
        self.assertEqual(attempts[0], attempts[1])

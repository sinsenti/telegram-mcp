import asyncio
import unittest

import test_control_group
from telegram_integration.listener import listen
from telegram_integration.reconnection import TelegramConnection
from test_worker_recovery import Client


class Session(Client):
    async def run_until_disconnected(self):
        return


class ListenerAlerts(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = test_control_group.ControlGroupTests.asyncTearDown
    setup_control = test_control_group.ControlGroupTests.setup_control

    async def asyncSetUp(self):
        await test_control_group.ControlGroupTests.asyncSetUp(self)
        await self.setup_control()
        self.groups.add(20)
        await self.app.handle(dict(action='monitor_enable'))
        self.sent.clear()

        async def page(group, after, size):
            if group == 20 and after < 102:
                return [dict(kind='history_message', group_id=20, message_id=102, sender_id=77,
                             text='#codex secret', created_at='2026-01-02T00:00:00+00:00')]
            return []

        self.telegram.history_page = page

    async def reconnect(self, seconds):
        connection = TelegramConnection(Session)
        connection.outage_seconds = seconds
        await listen(self.app, Session(), connection=connection)

    async def test_long_outage_reports_only_counts_in_control(self):
        await self.reconnect(121)
        self.assertIn((10, 'Telegram reconnected after 121s. Missed requests found: 1. '
                            'Recovered: 0. Queued: 1.'), self.sent)

    async def test_short_reconnects_do_not_repeat_or_lose_withheld_summary(self):
        await self.reconnect(120)
        self.private = False
        await self.reconnect(121)
        self.assertFalse([text for _, text in self.sent if 'reconnected' in text])
        self.private = True
        await self.reconnect(1)
        await self.reconnect(1)
        notices = [text for group, text in self.sent if group == 10 and 'reconnected' in text]
        self.assertEqual(len(notices), 1)
        self.assertIn('121s', notices[0])

    async def test_codex_expiry_alert_rearms_only_after_sign_in(self):
        from unittest.mock import AsyncMock
        self.codex.account_identity = AsyncMock(return_value=None)
        await self.reconnect(1)
        await self.reconnect(1)
        self.codex.account_identity.return_value = 'private@example.com'
        await self.reconnect(1)
        self.codex.account_identity.return_value = None
        await self.reconnect(1)
        self.assertEqual(len([text for group, text in self.sent
                              if group == 10 and 'codex login' in text]), 2)
        self.assertNotIn('private@example.com', str(self.sent))

    async def test_persistent_refresh_exit_during_session_alerts_once(self):
        from telegram_integration.health import ListenerHealth
        checks = asyncio.Queue()
        exits = asyncio.Queue()

        async def tick(seconds):
            await checks.get()

        async def sleep(seconds):
            if seconds == 30:
                exits.put_nowait(True)
                raise asyncio.CancelledError
            await asyncio.Future()

        health = ListenerHealth(self.root, sleep=tick)
        watcher = asyncio.create_task(health.watch())
        listener = asyncio.create_task(listen(self.app, Client(), health=health, sleep=sleep))
        try:
            async with asyncio.timeout(1):
                for _ in range(4):
                    await exits.get()
                    checks.put_nowait(True)
                await exits.get()
            self.assertEqual(len([text for group, text in self.sent
                                  if group == 10 and 'refresh worker' in text]), 1)
        finally:
            watcher.cancel()
            listener.cancel()
            await asyncio.gather(watcher, listener, return_exceptions=True)

    async def test_lost_ack_reuses_one_notice_and_incomplete_counts_stay_unknown(self):
        identities = {}

        async def offline(*args):
            raise TimeoutError('private failure')

        async def send(group, message, text, topic, *, random_id=None):
            if group == 10 and random_id not in identities:
                identities[random_id] = text
                raise TimeoutError('private failure')
            return '105'

        self.telegram.history_page = offline
        self.telegram.send_text = send
        await self.reconnect(120.5)
        await self.reconnect(1)
        self.assertEqual(len(identities), 1)
        text = next(iter(identities.values()))
        self.assertIn('120.5s', text)
        self.assertIn('Missed requests found: unknown', text)
        self.assertNotIn('private', text)
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertTrue(all(send['status'] == 'confirmed' for send in status['generated_sends']))

    async def test_replayed_live_and_history_request_count_once_in_outage_summary(self):
        app = self.app

        class Replayed(Session):
            async def catch_up(self):
                await app.handle(dict(action='telegram_event', kind='new_message', group_id=20,
                                      message_id=102, account_id=77, sender_id=77, text='#codex secret'))

        connection = TelegramConnection(Session)
        connection.outage_seconds = 125
        await listen(app, Replayed(), connection=connection)
        notices = [text for group, text in self.sent if group == 10 and 'reconnected' in text]
        self.assertEqual(len(notices), 1)
        self.assertIn('Missed requests found: 1.', notices[0])

    async def test_unmatched_replay_marks_only_known_history_count_incomplete(self):
        app = self.app

        class Replayed(Session):
            async def catch_up(self):
                for identity in (102, 103):
                    await app.handle(dict(action='telegram_event', kind='new_message', group_id=20,
                                          message_id=identity, account_id=77, sender_id=77, text='#codex secret'))

        connection = TelegramConnection(Session)
        connection.outage_seconds = 125
        await listen(app, Replayed(), connection=connection)
        notice, = [text for group, text in self.sent if group == 10 and 'reconnected' in text]
        self.assertIn('at least 1 (incomplete)', notice)

import asyncio
import unittest
from datetime import datetime, timedelta, timezone

import test_commands
from telegram_integration.application import Application
from telegram_integration.contracts import Message, RunResult


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = test_commands.CommandTests.asyncTearDown
    self_id = test_commands.CommandTests.self_id
    latest = test_commands.CommandTests.latest

    async def asyncSetUp(self):
        await test_commands.CommandTests.asyncSetUp(self)
        self.sources = {}

        async def message(group, identity):
            return self.sources[identity]

        self.telegram.message = message

    def event(self, identity, text, *, topic=2, reply=None, age=0, **extra):
        self.sources[identity] = Message(10, identity, text, topic_id=topic, reply_to_id=reply)
        created = datetime.now(timezone.utc) - timedelta(seconds=age)
        return test_commands.CommandTests.event(self, identity, text, created_at=created.isoformat(), **extra)

    async def states(self):
        status = await self.app.handle({'action': 'monitor_status'})
        return [(r['message_id'], r['status']) for r in status['requests']]

    async def test_cancel_only_request_survives_restart_and_duplicate_events(self):
        original = self.event(101, '#codex task')
        command = self.event(102, '#CANCEL', reply=2)
        await self.app.handle(original)
        await self.app.handle(command)
        self.assertEqual(await self.states(), [(101, 'cancelled')])
        self.assertIn('101', self.sent[-1][2])
        self.assertEqual(self.sent[-1][1::2], (102, 2))

        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog)
        await self.app.handle(original)
        await self.app.handle(command)
        self.assertEqual((await self.app.handle({'action': 'dispatch_pending'}))['status'], 'idle')
        self.assertEqual(self.codex.runs, [])
        self.assertEqual(len([s for s in self.sent if s[1] == 102]), 1)

    async def test_reply_only_withdraws_that_source_even_while_another_turn_runs(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def run(chat, cwd, prompt, **kwargs):
            started.set()
            await finish.wait()
            return RunResult('Done', 'Original result', 'turn')

        self.codex.run = run
        await self.app.handle(self.event(101, '#codex first'))
        worker = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        try:
            await asyncio.wait_for(started.wait(), 1)
            await self.app.handle(self.event(102, '#codex second'))
            await self.app.handle(self.event(103, '#codex third'))
            await self.app.handle(self.event(104, '#cancel', reply=103, topic=4))
            await asyncio.wait_for(self.app.handle(self.event(105, '#cancel', reply=102)), 1)
            await self.app.handle(self.event(106, '#cancel', reply=102))
            self.assertEqual(await self.states(), [(101, 'running'), (102, 'cancelled'), (103, 'pending')])
            self.assertFalse(worker.done())
        finally:
            finish.set()
            await worker

    async def test_number_requires_current_direct_reply_and_does_not_shift(self):
        await self.app.handle(self.event(101, '#codex first'))
        await self.app.handle(self.event(102, '#codex second'))
        await self.app.handle(self.event(103, '#cancel'))
        self.assertIn('1. Request 101', self.sent[-1][2])
        self.assertIn('2. Request 102', self.sent[-1][2])
        first = 200 + len(self.sent)
        await self.app.handle(self.event(104, '#cancel'))
        current = 200 + len(self.sent)
        await self.app.handle(self.event(210, '1', reply=first))
        await self.app.handle(self.event(211, '2', reply=current, topic=4))
        await self.app.handle(self.event(212, '2', reply=current, sender_id=4))
        await self.app.handle(self.event(213, '2', reply=current, kind='history_message'))
        self.assertEqual(await self.states(), [(101, 'pending'), (102, 'pending')])
        await self.app.handle(self.event(214, '#codex third'))
        await self.app.handle(self.event(215, '2', reply=current))
        await self.app.handle(self.event(216, '1', reply=current))
        self.assertEqual(await self.states(), [(101, 'pending'), (102, 'cancelled'), (214, 'pending')])

    async def test_old_catchup_command_requires_fresh_confirmation_of_earlier_request(self):
        events = [self.event(101, '#codex first', kind='history_message', age=400),
                  self.event(102, '#cancel', kind='history_message', age=301),
                  self.event(103, '#codex later', kind='history_message', age=100)]

        async def page(group, after, limit):
            return [event for event in events if event['message_id'] > after]

        self.telegram.history_page = page
        await self.app.handle({'action': 'monitor_catch_up'})
        self.assertEqual(await self.states(), [(101, 'pending'), (103, 'pending')])
        self.assertIn('confirm', self.sent[-1][2])
        self.assertIn('101', self.sent[-1][2])
        self.assertNotIn('103', self.sent[-1][2])
        prompt = 200 + len(self.sent)
        await self.app.handle(self.event(210, '1', reply=prompt, age=301))
        self.assertEqual(await self.states(), [(101, 'pending'), (103, 'pending')])
        await self.app.handle(self.event(211, '1', reply=prompt))
        self.assertEqual(await self.states(), [(101, 'cancelled'), (103, 'pending')])

    async def test_confirmation_after_dispatch_does_not_cancel_next_pending(self):
        await self.app.handle(self.event(101, '#codex first'))
        await self.app.handle(self.event(102, '#cancel', age=310))
        prompt = 200 + len(self.sent)
        await self.app.handle(self.event(103, '#codex next'))
        await self.app.handle({'action': 'dispatch_pending'})
        await self.app.handle(self.event(210, '1', reply=prompt))
        self.assertIn('no longer queued', self.sent[-1][2])
        self.assertEqual(await self.states(), [(101, 'finished'), (103, 'pending')])

    async def test_confirmation_expires_on_reconnect(self):
        await self.app.handle(self.event(101, '#codex first'))
        await self.app.handle(self.event(102, '#cancel', age=310))
        prompt = 200 + len(self.sent)
        await self.app.handle({'action': 'monitor_enable'})
        await self.app.handle(self.event(210, '1', reply=prompt))
        self.assertEqual(await self.states(), [(101, 'pending')])

    async def test_confirmation_after_ten_minutes_cannot_withdraw(self):
        from unittest.mock import patch

        await self.app.handle(self.event(101, '#codex first'))
        with patch('time.monotonic', return_value=2000):
            await self.app.handle(self.event(102, '#cancel', age=310))
        prompt = 200 + len(self.sent)
        with patch('time.monotonic', return_value=2601):
            await self.app.handle(self.event(210, '1', reply=prompt))
        self.assertEqual(await self.states(), [(101, 'pending')])

    async def test_duplicate_after_reply_setup_failure_cannot_pick_another_target(self):
        await self.app.handle(self.event(101, '#codex first'))
        command = self.event(103, '#cancel')

        async def offline():
            raise ConnectionError()

        self.telegram.self_id = offline
        await self.app.handle(command)
        self.telegram.self_id = self.self_id
        self.assertEqual(await self.states(), [(101, 'cancelled')])
        await self.app.handle(self.event(102, '#codex delayed'))
        await self.app.handle(command)
        self.assertEqual(await self.states(), [(101, 'cancelled'), (102, 'pending')])

    async def test_deleted_and_unmarked_requests_leave_one_candidate(self):
        from telegram_integration.contracts import MissingMessage

        for identity in (101, 102, 103):
            await self.app.handle(self.event(identity, '#codex task'))
        self.sources[101] = Message(10, 101, 'withdrawn', topic_id=2)

        async def message(group, identity):
            if identity == 102:
                raise MissingMessage('Deleted')
            return self.sources[identity]

        self.telegram.message = message
        await self.app.handle(self.event(104, '#cancel'))
        self.assertIn('Cancelled queued request 103', self.sent[-1][2])
        for _ in range(3):
            await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(await self.states(), [(101, 'cancelled'), (102, 'cancelled'), (103, 'cancelled')])
        self.assertFalse(self.codex.runs)

    async def test_confirmation_identity_survives_edit_and_restart(self):
        await self.app.handle(self.event(101, '#codex first'))
        await self.app.handle(self.event(102, '#cancel', age=310))
        prompt = 200 + len(self.sent)
        await self.app.handle(self.event(210, '1', reply=prompt))
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog)
        await self.app.handle(self.event(210, '#codex edited', kind='history_message'))
        self.assertEqual(await self.states(), [(101, 'cancelled')])

    async def test_read_only_command_does_not_apply_hold_after_a_failed_drain(self):
        await self.app.handle(self.event(101, '#codex task'))
        ids = []

        async def lost(group, reply, text, topic, *, random_id):
            ids.append(random_id)
            raise TimeoutError()

        send = self.telegram.send_text
        self.telegram.send_text = lost
        await self.app.handle(self.event(102, '#help'))
        await self.app.handle(self.event(103, '#cancel'))
        self.telegram.send_text = send
        source = self.sources.pop(103)
        await self.app.handle(dict(action='telegram_send_ack', random_id=ids[0], message_id=204))
        self.sources[103] = source
        await self.app.handle(self.event(105, '#status'))
        self.assertEqual(await self.states(), [(101, 'pending')])
        await self.app.handle({'action': 'monitor_refresh'})
        self.assertEqual(await self.states(), [(101, 'cancelled')])

    async def test_cancel_selection_is_bound_to_a_telegram_sized_page(self):
        for identity in range(101, 351):
            await self.app.handle(self.event(identity, '#codex task'))
        await self.app.handle(self.event(351, '#cancel'))
        pages = [text for _, reply, text, _ in self.sent if reply == 351]
        self.assertTrue(all(len(page.encode('utf-16-le')) <= 8000 for page in pages))
        self.assertIn('250. Request 350', pages[-1])
        await self.app.handle(self.event(401, '250', reply=202))
        self.assertEqual((await self.states())[-1], (350, 'pending'))
        await self.app.handle(self.event(402, '250', reply=201 + len(pages)))
        self.assertEqual((await self.states())[-1], (350, 'cancelled'))

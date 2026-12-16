import asyncio
import unittest

import test_monitoring
from telegram_integration.application import Application
from telegram_integration.contracts import Message, RunResult


class CommandTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = test_monitoring.MonitoringTests.asyncTearDown
    self_id = test_monitoring.MonitoringTests.self_id
    latest = test_monitoring.MonitoringTests.latest

    async def asyncSetUp(self):
        await test_monitoring.MonitoringTests.asyncSetUp(self)
        self.sent = []
        self.messages = {}

        async def send(group, reply, text, topic):
            self.sent.append((group, reply, text, topic))
            return '100' if reply is None else str(200 + len(self.sent))

        async def message(group, identity):
            return Message(group, identity, self.messages[identity], topic_id=2)

        self.telegram.send_text = send
        self.telegram.message = message
        await self.app.handle({'action': 'monitor_enable'})

    def event(self, identity, text, **extra):
        self.messages[identity] = text
        event = dict(action='telegram_event', kind='new_message', group_id=10,
                     message_id=identity, sender_id=77, account_id=77, text=text,
                     created_at='2026-01-02T00:00:00+00:00')
        event.update(extra)
        return event

    async def test_ready_group_advertises_help(self):
        self.assertIn('#help', self.sent[0][2])

    async def test_help_during_execution_replies_once_in_original_topic(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def run(chat, cwd, prompt, **kwargs):
            started.set()
            await finish.wait()
            return RunResult('Done', 'Hello', 'turn')

        self.codex.run = run
        await self.app.handle(self.event(101, 'please #codex write a greeting'))
        worker = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        try:
            await asyncio.wait_for(started.wait(), 1)
            query = self.event(102, '#HeLp #codex')
            for _ in range(2):
                await asyncio.wait_for(self.app.handle(query), 1)
            replies = [(g, text, t) for g, reply, text, t in self.sent if reply == 102]
            self.assertEqual(len(replies), 1)
            group, text, topic = replies[0]
            self.assertEqual((group, topic), (10, 2))
            self.assertIn('#help', text)
            self.assertIn('#codex ', text)
            self.assertIn('#link', text)
            self.assertIn('interrupt', text.lower())
            self.assertNotIn('#steer', text)
            self.assertNotIn(str(self.root), text)
            self.assertFalse(worker.done())
        finally:
            finish.set()
            await worker
        self.assertEqual((await self.app.handle({'action': 'dispatch_pending'}))['status'], 'idle')

    async def test_deferred_steering_is_ignored_while_followups_wait(self):
        started, finish = asyncio.Event(), asyncio.Event()
        turns = []

        async def run(chat, cwd, prompt, **kwargs):
            turn = f'turn-{len(turns) + 1}'
            turns.append((chat, turn))
            await kwargs['on_turn_accepted'](turn)
            started.set()
            await finish.wait()
            return RunResult('Done', 'Hello', turn)

        self.codex.run = run
        await self.app.handle(self.event(101, '#codex write a greeting'))
        worker = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        try:
            await asyncio.wait_for(started.wait(), 1)
            steer = self.event(102, '#steer change the greeting', reply_to_id=101)
            self.assertEqual((await asyncio.wait_for(self.app.handle(steer), 1))['status'], 'ignored')
            self.assertFalse(any(reply == 102 for _, reply, _, _ in self.sent))
            await self.app.handle(self.event(103, '#codex translate it'))
            status = await self.app.handle({'action': 'monitor_status'})
            self.assertEqual([(r['message_id'], r['status']) for r in status['requests']],
                             [(101, 'running'), (103, 'pending')])
            self.assertFalse(worker.done())
        finally:
            finish.set()
            first = await worker
        self.assertEqual(first['status'], 'finished', first)
        second = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(second['status'], 'finished', second)
        self.assertEqual(turns, [(first['chat_id'], 'turn-1'), (first['chat_id'], 'turn-2')])

    async def test_catchup_and_live_queries_share_durable_reply_identity(self):
        queries = [self.event(m, '#help', kind='history_message') for m in (101, 102)]
        await self.app.handle(dict(queries[0], kind='new_message'))

        async def page(group, after, limit):
            return [q for q in queries if q['message_id'] > after]

        self.telegram.history_page = page
        await self.app.handle({'action': 'monitor_catch_up'})
        self.assertEqual([reply for _, reply, _, _ in self.sent if reply], [101, 102])
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog)
        await self.app.handle(dict(queries[1], kind='new_message'))
        await self.app.handle({'action': 'monitor_catch_up'})
        self.assertEqual([reply for _, reply, _, _ in self.sent if reply], [101, 102])

    async def test_only_original_owner_commands_are_answered(self):
        await self.app.handle(self.event(101, '#help'))
        echo = 202
        for change in ({'edited': True}, {'kind': 'edited_message'}, {'forwarded': True},
                       {'sender_id': 9}, {'account_id': 9}, {'message_id': 99},
                       {'message_id': echo}, {'group_id': 20}):
            await self.app.handle(self.event(103, '#help', **change))
        for text in ('see #help', '#helpp', '#helpdesk', '#ordinary'):
            await self.app.handle(self.event(104, text))
        self.assertEqual([reply for _, reply, _, _ in self.sent if reply], [101])
        task = await self.app.handle(self.event(105, '#ordinary see #help and #codex'))
        self.assertEqual(task['status'], 'admitted')

    async def test_existing_link_command_is_case_insensitive(self):
        async def listing(project_id, cwd):
            return [dict(chat_id='chat', title='Existing', project_id=project_id, cwd=str(cwd))]

        self.codex.list_chats = listing
        result = await self.app.handle(self.event(101, '#LiNk'))
        self.assertEqual(result['status'], 'chat_choice', result)

    async def test_deleted_missed_query_does_not_stay_held(self):
        from telegram_integration.contracts import MissingMessage

        async def page(group, after, limit):
            return [self.event(101, '#help', kind='history_message')]

        async def missing(group, identity):
            raise MissingMessage('Deleted')

        self.telegram.history_page = page
        self.telegram.message = missing
        await self.app.handle({'action': 'monitor_catch_up'})
        self.assertEqual((await self.app.handle({'action': 'monitor_status'}))['held_events'], [])
        self.assertEqual(len(self.sent), 1)

    async def test_lost_help_ack_reconciles_exact_send_before_releasing_held_task(self):
        identities = []

        async def send(group, message, text, topic, *, random_id):
            identities.append(random_id)
            if len(identities) == 1:
                raise TimeoutError('Lost acknowledgment')
            return '203'

        self.telegram.send_text = send
        await self.app.handle(self.event(101, '#help'))
        for identity in (102, 203):
            self.assertEqual((await self.app.handle(self.event(identity, '#codex task')))['status'], 'held')
        from telegram_integration.health import read_health
        (self.root/'state.sqlite').symlink_to(self.root/'db')
        self.assertEqual(read_health(self.root)['recovery_blockers'], {'send': 1, 'held': 2})
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog)
        await self.app.handle({'action': 'monitor_refresh'})
        self.assertEqual(identities, [identities[0]] * 2)
        report = await self.app.handle({'action': 'monitor_status'})
        self.assertEqual([r['message_id'] for r in report['requests']], [102])

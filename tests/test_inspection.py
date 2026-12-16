import asyncio
import unittest

import test_commands
from telegram_integration.contracts import RunResult


class InspectionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_commands.CommandTests.asyncSetUp
    asyncTearDown = test_commands.CommandTests.asyncTearDown
    self_id = test_commands.CommandTests.self_id
    latest = test_commands.CommandTests.latest
    event = test_commands.CommandTests.event

    def reply(self, identity):
        replies = [text for _, reply, text, _ in self.sent if reply == identity]
        self.assertEqual(len(replies), 1, self.sent)
        return replies[0]

    async def test_inspect_running_topic_and_project_in_admission_order(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def run(chat, cwd, prompt, **kwargs):
            started.set()
            await finish.wait()
            return RunResult('Done', 'Hello', 'turn')

        self.codex.run = run
        await self.app.handle(self.event(101, '#status'))
        self.assertIn('No requests', self.reply(101))
        await self.app.handle(self.event(102, '#codex private text', topic_id=2))
        worker = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        try:
            await asyncio.wait_for(started.wait(), 1)
            await self.app.handle(self.event(104, '#codex other topic', topic_id=3))
            await self.app.handle(self.event(103, '#codex follow-up', topic_id=2))
            for identity, command in ((105, '#STATUS'), (106, '#queue')):
                await asyncio.wait_for(self.app.handle(self.event(identity, command)), 1)
            status = self.reply(105)
            self.assertIn('102 · running', status)
            self.assertIn('103 · pending', status)
            self.assertNotIn('104', status)
            queue = self.reply(106)
            self.assertLess(queue.index('102 · running'), queue.index('104 · pending'))
            self.assertLess(queue.index('104 · pending'), queue.index('103 · pending'))
            self.assertNotIn('private text', queue)
            self.assertFalse(worker.done())
        finally:
            finish.set()
            await worker

    async def test_only_private_control_answers_global_queries_live_and_after_catchup(self):
        groups = {10, 20, 30}
        private = True

        async def allowed(folder):
            return groups

        async def owner_only(group, owner):
            return private and group == 30 and owner == 77

        self.telegram.allowed_groups = allowed
        self.telegram.owner_only = owner_only
        await self.app.handle(dict(action='configure_control', group_id=30))
        await self.app.handle(dict(action='monitor_enable'))
        await self.app.handle(self.event(101, '#codex first', topic_id=2))
        await self.app.handle(self.event(102, '#codex second', group_id=20, topic_id=3))
        await self.app.handle(self.event(103, '#queue all'))
        self.assertIn('Codex Control', self.reply(103))
        self.assertNotIn('102', self.reply(103))
        await self.app.handle(self.event(104, '#queue'))
        self.assertNotIn('102', self.reply(104))

        query = self.event(105, '#QuEuE ALL', group_id=30)
        await self.app.handle(query)
        self.assertIn('Group 10 · Topic 2 · Message 101', self.reply(105))
        self.assertIn('Group 20 · Topic 3 · Message 102', self.reply(105))

        missed = self.event(106, '#queue all', group_id=30, kind='history_message')
        await self.app.handle(self.event(107, '#codex newer', topic_id=2))

        async def page(group, after, limit):
            if group != 30:
                return []
            return [q for q in (dict(query, kind='history_message'), missed) if q['message_id'] > after]

        self.telegram.history_page = page
        await self.app.handle(dict(action='monitor_catch_up'))
        self.reply(105)
        self.assertIn('Message 107', self.reply(106))
        private = False
        await self.app.handle(self.event(108, '#queue all', group_id=30))
        private = True
        groups.remove(30)
        await self.app.handle(self.event(109, '#queue all', group_id=30))
        self.assertFalse(any(reply in (108, 109) for _, reply, _, _ in self.sent))
        self.assertFalse(self.codex.runs)

    async def test_health_is_an_allowlisted_snapshot_and_leaves_work_pending(self):
        import fcntl
        import json
        import time

        lock = (self.root/'listener.lock').open('w')
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time()
        observed = dict(checked_at=now, last_sync=now-60, connection='connected',
                        authorization='authorized', dispatch='stalled', refresh='active',
                        codex='/home/private/secret', reason='exception with token')
        (self.root/'health.json').write_text(json.dumps(observed))
        await self.app.handle(self.event(101, '#codex pending', topic_id=2))
        await self.app.handle(self.event(102, '#health'))
        health = self.reply(102)
        for expected in ('Listener running', 'Telegram connected', 'authorized', 'Dispatch stalled',
                         'Refresh active', 'Codex unknown', 'Last sync 1 min ago', 'Recovery blockers'):
            self.assertIn(expected, health)
        self.assertNotIn('private', health)
        self.assertNotIn('token', health)
        self.assertFalse(self.codex.runs)
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertEqual([r['status'] for r in status['requests']], ['pending'])

    async def test_topic_reports_last_outcome_while_group_queue_is_empty(self):
        await self.app.handle(self.event(101, '#codex write a greeting', topic_id=2))
        await self.app.handle(dict(action='dispatch_pending'))
        await self.app.handle(self.event(102, '#status'))
        self.assertIn('101 · finished', self.reply(102))
        await self.app.handle(self.event(103, '#queue'))
        self.assertIn('No requests', self.reply(103))
        self.assertEqual(len(self.codex.runs), 1)

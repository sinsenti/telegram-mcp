import asyncio

from parallel_support import WorktreeCase


class Worktrees(WorktreeCase):
    async def link(self, topic):
        command = dict(action='link', group_id=10, topic_id=topic)
        choices = await self.app.handle(command)
        self.assertEqual([x['chat_id'] for x in choices['choices']], ['test-' + str(topic)])
        result = await self.app.handle(dict(command, choice_id=choices['choice_id'], choice=1))
        self.assertEqual(result['status'], 'linked', result)

    async def enqueue(self, topic):
        result = await self.app.handle(
            dict(
                action='telegram_event',
                kind='new_message',
                group_id=10,
                topic_id=topic,
                message_id=100 + topic,
                sender_id=77,
                account_id=77,
                text='#codex greet',
            )
        )
        self.assertEqual(result['status'], 'admitted', result)

    async def test_only_canonical_link_in_verified_checkout_survives_restart(self):
        self.chats.append(dict(self.chats[0], chat_id='legacy', project_id=None))
        await self.link(2)
        await self.reopen()
        await self.enqueue(2)
        self.release.set()
        result = await self.dispatch()
        self.assertEqual((result['status'], result['cwd']), ('finished', str(self.root / 'test-2')), result)

    async def test_distinct_branch_local_work_can_overlap(self):
        for topic in (2, 3):
            await self.link(topic)
            await self.enqueue(topic)
        for topic in (2, 3):
            await self.start(self.dispatch(), 'test-' + str(topic))
        self.release.set()
        self.assertEqual([r['status'] for r in await asyncio.gather(*self.workers)], ['finished'] * 2)

    async def test_shared_service_serializes_and_changed_branch_blocks(self):
        for rule in self.policy.values():
            rule['exclusive_resources'] = ['dev-database']
        await self.reopen()
        for topic in (2, 3):
            await self.link(topic)
            await self.enqueue(topic)
        first = await self.start(self.dispatch(), 'test-2')
        async with asyncio.timeout(2):
            self.assertEqual((await self.dispatch())['status'], 'busy')
        self.release.set()
        await first
        self.git('switch', '--detach', cwd=self.root / 'test-3')
        self.assertEqual((await self.dispatch())['status'], 'blocked')
        self.assertTrue(self.started.empty())

    async def test_another_catalog_project_owning_checkout_blocks_link(self):
        from telegram_integration.catalog import CodexProject

        self.catalog.projects += (CodexProject('elsewhere', 'other', (self.root / 'test-2',)),)
        result = await self.app.handle(dict(action='link', group_id=10, topic_id=2))
        self.assertEqual(result['status'], 'blocked')

    async def test_no_chat_creation_if_another_project_owns_the_checkout(self):
        from telegram_integration.catalog import CodexProject

        self.catalog.projects += (CodexProject('elsewhere', 'other', (self.root / 'test-2',)),)
        await self.enqueue(2)
        self.release.set()
        result = await self.dispatch()
        self.assertEqual(result['status'], 'blocked')
        self.assertFalse(result.get('chat_id'))

    async def test_control_approval_checks_checkout_again_when_owner_replies(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from test_approvals import request, review_token
        from telegram_integration.contracts import RunResult
        from telegram_integration.listener import deliver

        prompts = asyncio.Queue()
        messages = {}
        decisions = {}

        def message(text):
            mid = 500 + len(messages)
            messages[mid] = SimpleNamespace(
                id=mid, chat_id=11, sender_id=77, out=True, raw_text=text,
                date=datetime.now(timezone.utc), edit_date=None, fwd_from=None,
            )
            return messages[mid]

        async def send(group, source, text, topic, **options):
            if text.startswith('#permission'):
                self.assertEqual(group, 11)
                options['before_rpc']()
                prompts.put_nowait(text)
                return str(message(text).id)
            return '201'

        async def read(group, mid):
            self.assertEqual(group, 11)
            return messages[mid]

        async def private(group, owner):
            return (group, owner) == (11, 77)

        async def run(chat, cwd, prompt, **options):
            turn = chat + '-turn'
            await options['on_turn_accepted'](turn)
            params = request(threadId=chat, turnId=turn, cwd=str(cwd))
            decisions[chat] = await options['on_approval'](params)
            return RunResult('Done', 'Hello', turn)

        self.telegram.owner_only = private
        self.telegram.send_text = send
        self.telegram.review_message = read
        self.codex.run = run
        self.app.remote_approvals = True
        self.assertEqual((await self.app.handle(dict(action='configure_control', group_id=11)))['status'], 'configured')
        async with asyncio.timeout(10):
            for topic in (2, 3):
                await self.link(topic)
                await self.enqueue(topic)
            pending = {}
            for topic in (2, 3):
                worker = asyncio.create_task(self.dispatch())
                self.workers.append(worker)
                self.addCleanup(worker.cancel)
                text = await prompts.get()
                self.assertIn(f'Directory: {self.root / f"test-{topic}"}\n', text)
                pending[topic] = worker, review_token(text)
            self.git('switch', '--detach', cwd=self.root / 'test-3')
            for topic in (3, 2):
                worker, token = pending[topic]
                event = SimpleNamespace(chat_id=11, message=message('#approve ' + token))
                self.assertEqual((await deliver(self.app, event, 77))['status'], 'received')
                self.assertEqual((await worker)['status'], 'blocked' if topic == 3 else 'finished')
        self.assertEqual(decisions, {'test-2': 'accept'})

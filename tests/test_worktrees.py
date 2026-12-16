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

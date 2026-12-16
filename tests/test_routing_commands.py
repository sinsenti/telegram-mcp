import asyncio
import unittest
from unittest.mock import patch

import test_commands
from telegram_integration.catalog import CodexProject
from telegram_integration.contracts import Message, RunResult


class RoutingCommandTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = test_commands.CommandTests.asyncTearDown
    self_id = test_commands.CommandTests.self_id
    latest = test_commands.CommandTests.latest

    async def asyncSetUp(self):
        await test_commands.CommandTests.asyncSetUp(self)
        self.chats = [dict(chat_id='existing', title='Existing work',
                           project_id='server-help', cwd=str(self.project))]

        async def message(group, identity):
            return self.messages[group, identity]

        async def listing(project_id, cwd):
            return list(self.chats)

        self.telegram.message = message
        self.codex.list_chats = listing

    async def event(self, identity, text, reply=None, topic=2, group=10, **extra):
        self.messages[group, identity] = Message(group, identity, text, topic_id=topic, reply_to_id=reply)
        event = dict(action='telegram_event', kind='new_message', group_id=group,
                     message_id=identity, sender_id=77, account_id=77, text=text)
        event.update(extra)
        return await self.app.handle(event)

    async def test_project_inspects_exact_match_after_group_rename(self):
        await self.event(101, '#Project')
        self.telegram.name = 'renamed'
        await self.event(102, '#project')
        self.assertEqual([reply for _, reply, _, _ in self.sent], [None, 101, 102])
        for _, _, text, _ in self.sent[1:]:
            self.assertIn('help', text)
            self.assertNotIn(str(self.root), text)

    async def test_ambiguous_project_requires_direct_reply_and_followup_uses_selection(self):
        self.catalog.projects += (CodexProject('other', 'help', (self.root,)),)
        await self.event(101, '#project')
        text = self.sent[-1][2]
        self.assertIn('1. help', text)
        self.assertIn('2. help', text)
        self.assertNotIn(str(self.root), text)
        self.assertIn('10 minutes', text)
        await self.event(301, '2')
        await self.event(302, '2', reply=101)
        await self.event(303, '2', reply=202, topic=4)
        await self.event(304, '2', reply=202, sender_id=8)
        await self.event(305, '2', reply=202, edited=True)
        await self.event(306, '3', reply=202)
        self.assertEqual(len(self.sent), 2)
        selected = await self.event(307, '1', reply=202)
        self.assertEqual(selected['status'], 'assigned', selected)
        await self.event(307, '1', reply=202)
        await self.event(308, '2', reply=202)
        self.assertEqual(len(self.sent), 3)
        await self.event(309, '#codex continue')
        outcome = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(outcome['status'], 'finished', outcome)
        self.assertEqual(self.codex.created, [(self.project, 'server-help')])

    async def test_link_requires_direct_reply_to_latest_prompt(self):
        await self.event(101, '#link')
        await self.event(102, '#link')
        await self.event(103, '#link', topic=4)
        await self.event(301, '1')
        await self.event(302, '1', reply=202)
        await self.event(303, '1', reply=204)
        await self.event(304, '1', reply=203, forwarded=True)
        self.assertEqual(len(self.sent), 4)
        linked = await self.event(305, '1', reply=203)
        self.assertEqual(linked['status'], 'linked', linked)
        await self.event(306, '1', reply=203)
        await self.event(305, '1', reply=203)
        self.assertEqual(len(self.sent), 5)
        await self.event(307, '#codex continue')
        outcome = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual((outcome['status'], outcome.get('chat_id')), ('finished', 'existing'))

    async def test_duplicate_prompt_cannot_extend_ten_minute_deadline(self):
        with patch('telegram_integration.routing_commands.monotonic', create=True) as clock:
            clock.return_value = 10
            await self.event(101, '#link')
            clock.return_value = 609
            await self.event(101, '#link')
            clock.return_value = 610
            expired = await self.event(301, '1', reply=202)
            self.assertNotEqual(expired['status'], 'linked')
            await self.event(302, '#link')
            prompt = 200 + len(self.sent)
            clock.return_value = 1209
            selected = await self.event(303, '1', reply=prompt)
            self.assertEqual(selected['status'], 'linked')

    async def test_reconnect_and_history_replies_require_a_new_prompt(self):
        await self.event(101, '#link')
        history = await self.event(301, '1', reply=202, kind='history_message')
        self.assertNotEqual(history['status'], 'linked')
        await self.app.handle({'action': 'monitor_enable'})
        await self.event(101, '#link')
        stale = await self.event(302, '1', reply=202)
        self.assertNotEqual(stale['status'], 'linked')
        self.assertEqual(len(self.sent), 2)

    async def test_changed_root_and_removed_project_require_fresh_choices(self):
        self.catalog.projects += (CodexProject('other', 'help', (self.root,)),)
        original = self.catalog.projects
        for index, changed in enumerate(((CodexProject('server-help', 'help', (self.root,)),), ())):
            self.catalog.projects = original
            await self.event(101 + index, '#project')
            self.catalog.projects = changed
            result = await self.event(301 + index, '1', reply=200 + len(self.sent))
            self.assertEqual(result['status'], 'blocked')
            self.assertEqual(self.sent[-1][1], 301 + index)
            self.assertIn('#project', self.sent[-1][2])
            self.assertNotIn(str(self.root), self.sent[-1][2])
        self.catalog.projects = original
        self.assertEqual((await self.event(105, '#project'))['status'], 'project_choice')

    async def test_other_topic_project_selection_cannot_redirect_bound_group(self):
        self.catalog.projects += (CodexProject('other', 'help', (self.root,)),)
        await self.event(101, '#project')
        await self.event(102, '#project', topic=4)
        await self.event(301, '1', reply=202)
        await self.event(302, '#link')
        await self.event(303, '1', reply=200 + len(self.sent))
        stale = await self.event(304, '2', reply=203, topic=4)
        self.assertNotEqual(stale['status'], 'assigned')
        await self.event(305, '#codex continue')
        outcome = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual((outcome['status'], outcome.get('chat_id')), ('finished', 'existing'))

    async def test_link_does_not_replace_a_chat_created_after_the_prompt(self):
        await self.event(101, '#link')
        await self.event(102, '#codex first')
        first = await self.app.handle({'action': 'dispatch_pending'})
        stale = await self.event(301, '1', reply=202)
        self.assertNotEqual(stale['status'], 'linked')
        await self.event(302, '#codex continue')
        second = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(second['chat_id'], first['chat_id'])

    async def test_commands_during_turn_respond_without_changing_ownership(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def run(chat, cwd, prompt, **kwargs):
            started.set()
            await finish.wait()
            return RunResult('Done', 'Hello', 'turn')

        self.codex.run = run
        await self.event(101, '#codex first')
        worker = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(self.event(102, '#project'), 1)
            self.assertIn('help', self.sent[-1][2])
            await asyncio.wait_for(self.event(103, '#link'), 1)
            self.assertIn('active', self.sent[-1][2])
            self.assertIn('#link', self.sent[-1][2])
            self.assertFalse(worker.done())
        finally:
            finish.set()
            result = await worker
        self.assertEqual(result['chat_id'], 'actual-chat')

    async def test_ambiguous_names_distinguishable_and_unrelated_details_private(self):
        self.catalog.projects += (CodexProject('other', 'help', (self.root,)),
                                   CodexProject('private', 'Private project', (self.project,)))
        await self.event(101, '#project')
        text = self.sent[-1][2]
        self.assertNotIn('Private project', text)
        choices = text.splitlines()[1:]
        self.assertNotEqual(choices[0][3:], choices[1][3:])
        await self.event(301, '1', reply=202)
        self.chats[0]['title'] = 'Question about /home/private/identity token=secret'
        await self.event(302, '#link')
        text = self.sent[-1][2]
        self.assertIn('1. ', text)
        self.assertNotIn('private', text)
        self.assertNotIn('secret', text)

    async def test_empty_list_and_wrong_topic_do_not_offer_invalid_prompts(self):
        self.chats = []
        await self.event(101, '#link')
        self.assertIn('No eligible', self.sent[-1][2])
        await self.event(102, '#link', topic=None)
        self.assertEqual(self.sent[-1][1], 102)
        self.assertIn('topic', self.sent[-1][2])

    async def test_recovered_project_query_is_current_and_numeric_history_is_inert(self):
        self.telegram.name = 'missing'
        async def page(group, after, limit):
            self.messages[10, 101] = Message(10, 101, '#project', topic_id=2)
            return [dict(kind='history_message', group_id=group, message_id=101, sender_id=77,
                         text='#project', created_at='2026-01-02T00:00:00+00:00')]

        self.telegram.history_page = page
        await self.app.handle({'action': 'monitor_catch_up'})
        self.assertNotIn('1. help', self.sent[-1][2])
        self.assertIn('locally', self.sent[-1][2])
        await self.event(301, '1', reply=202, kind='history_message')
        self.assertEqual((await self.event(302, '#project'))['status'], 'project_choice')

    async def test_link_checks_project_scope_and_numbers_cannot_predate_prompt(self):
        self.catalog.projects += (CodexProject('other', 'help', (self.root,)),
                                   CodexProject('private', 'Private project', (self.project,)))
        await self.event(101, '#link')
        self.assertNotIn('Private project', self.sent[-1][2])
        self.assertNotEqual((await self.event(102, '1', reply=202))['status'], 'assigned')
        chosen = await self.event(301, '1', reply=202)
        self.assertEqual(chosen['status'], 'assigned')
        self.assertIn('#link', self.sent[-1][2])

    async def test_revocation_during_catalog_read_leaves_no_assignment_or_pending_send(self):
        self.catalog.projects += (CodexProject('other', 'help', (self.root,)),)
        await self.event(101, '#project')
        groups = {10}

        async def allowed(folder):
            return groups.copy()

        def revoke_during_refresh():
            groups.clear()
            return self.catalog.projects

        self.telegram.allowed_groups = allowed
        refresh = self.catalog.refresh
        self.catalog.refresh = revoke_during_refresh
        await self.event(301, '1', reply=202)
        self.catalog.refresh = refresh
        groups.add(10)
        await self.app.handle({'action': 'monitor_refresh'})
        result = await self.event(302, '#project')
        self.assertEqual(result['status'], 'project_choice', result)

    async def test_long_lists_fit_telegram_and_bind_each_reply_to_presented_choices(self):
        self.chats = [dict(self.chats[0], chat_id=str(i), title=f"Chat {i} " + 'work ' * 20)
                      for i in range(1, 81)]
        await self.event(101, '#link')
        pages = [text for _, reply, text, _ in self.sent if reply == 101]
        self.assertTrue(all(len(page.encode('utf-16-le')) <= 8000 for page in pages))
        self.assertIn('80. Chat 80', pages[-1])
        self.assertNotEqual((await self.event(301, '80', reply=202))['status'], 'linked')
        result = await self.event(302, '80', reply=200 + len(self.sent))
        self.assertEqual(result['chat_id'], '80')

    async def test_deleted_link_is_ignored_before_offering_choices(self):
        from telegram_integration.contracts import MissingMessage

        async def deleted(group, identity):
            raise MissingMessage('Deleted')

        self.telegram.message = deleted
        self.assertEqual((await self.event(101, '#link'))['status'], 'ignored')
        self.assertEqual(len(self.sent), 1)

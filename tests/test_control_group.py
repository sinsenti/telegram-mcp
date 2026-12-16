import unittest

from telegram_integration.application import Application
import test_routing


class ControlGroupTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_routing.RoutingTests.asyncSetUp
    asyncTearDown = test_routing.RoutingTests.asyncTearDown

    async def setup_control(self):
        self.groups = {10}
        self.private = True
        self.sent = []

        async def allowed(folder):
            return self.groups

        async def self_id():
            return 77

        async def owner_only(group, owner):
            if isinstance(self.private, Exception):
                raise self.private
            return self.private and owner == 77 and group == 10

        async def latest(group):
            return 100

        async def send(group, message, text, topic, *, random_id=None):
            self.sent.append((group, text))
            return '101'

        self.telegram.allowed_groups = allowed
        self.telegram.self_id = self_id
        self.telegram.owner_only = owner_only
        self.telegram.latest_message_id = latest
        self.telegram.send_text = send
        return await self.app.handle(dict(action='configure_control', group_id=10))

    async def test_control_identity_survives_restart_rename_and_name_collision(self):
        result = await self.setup_control()
        self.assertEqual(result, {'status': 'configured', 'group_id': 10})
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram, self.codex, self.catalog)
        self.groups.add(20)
        self.telegram.name = 'Renamed'
        status = await self.app.handle(dict(action='monitor_enable'))
        self.assertEqual(status['control_group'], {'group_id': 10, 'status': 'verified'})
        self.assertIn('Codex Control', dict(self.sent)[10])
        self.assertNotIn('#codex', dict(self.sent)[10])
        self.assertIn('#codex', dict(self.sent)[20])

    async def test_control_help_only_advertises_operational_commands(self):
        from telegram_integration.contracts import Message
        await self.setup_control()
        await self.app.handle(dict(action='monitor_enable'))

        async def message(group, identity):
            return Message(group, identity, '#help')

        self.telegram.message = message
        await self.app.handle(dict(action='telegram_event', group_id=10, message_id=102,
                                   account_id=77, sender_id=77, text='#help', kind='new_message'))
        self.assertEqual(len(self.sent), 2)
        self.assertIn('#help', self.sent[-1][1])
        self.assertNotIn('#codex', self.sent[-1][1])
        self.assertNotIn('#link', self.sent[-1][1])

    async def test_missing_folder_verification_updates_local_status(self):
        await self.setup_control()

        async def offline(folder):
            raise TimeoutError()

        self.telegram.allowed_groups = offline
        await self.app.handle(dict(action='monitor_refresh'))
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertEqual(status['control_group']['status'], 'blocked')
        self.assertFalse(self.sent)

    async def test_reserved_group_cannot_route_link_or_run_tasks(self):
        await self.setup_control()
        await self.app.handle(dict(action='monitor_enable'))
        for action in ('project', 'link', 'task'):
            result = await self.app.handle(dict(action=action, group_id=10, topic_id=2,
                                                message_id=102, destination='test'))
            self.assertEqual(result['status'], 'blocked', result)
            self.assertIn('Codex Control', result['reason'])
        result = await self.app.handle(dict(action='telegram_event', group_id=10, message_id=102,
                                            account_id=77, sender_id=77, text='#codex', kind='new_message'))
        self.assertEqual(result['status'], 'ignored')
        self.assertFalse((await self.app.handle(dict(action='monitor_status')))['requests'])
        self.assertFalse(self.codex.runs)

    async def test_unverified_control_is_withheld_locally_and_revalidated_on_replay(self):
        await self.setup_control()

        async def lost(group, message, text, topic, *, random_id=None):
            raise TimeoutError()

        send = self.telegram.send_text
        self.telegram.send_text = lost
        await self.app.handle(dict(action='monitor_enable'))
        self.telegram.send_text = send
        for self.private in (False, None, TimeoutError('private diagnostics')):
            result = await self.app.handle(dict(action='reconcile_reports'))
            self.assertEqual(result['status'], 'blocked')
            self.assertFalse(self.sent)
            state = (await self.app.handle(dict(action='monitor_status')))['control_group']
            self.assertEqual(state['status'], 'blocked')
            self.assertIn('owner-only', state['reason'])
            self.assertNotIn('private diagnostics', str(state))
        self.private = True
        self.groups.clear()
        status = await self.app.handle(dict(action='monitor_refresh'))
        self.assertIn('folder', status['control_group']['reason'])
        self.assertFalse(self.sent)


    async def test_cannot_repurpose_an_assigned_project_or_unverified_group(self):
        await self.app.handle(dict(action='project', group_id=10))
        result = await self.setup_control()
        self.assertEqual(result['status'], 'blocked')
        self.groups.add(20)
        result = await self.app.handle(dict(action='configure_control', group_id=20))
        self.assertEqual(result['status'], 'blocked')
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertEqual(status['control_group']['status'], 'unconfigured')


class ControlAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_current_private_channel_with_sole_creator_qualifies(self):
        from types import SimpleNamespace
        from telethon.tl import functions, types
        from telegram_integration.telegram import TelethonAdapter
        from test_telegram import Client

        class MembershipClient(Client):
            async def __call__(self, request):
                if isinstance(request, functions.channels.GetFullChannelRequest):
                    return SimpleNamespace(full_chat=full, chats=[entity])
                return await super().__call__(request)

        entity = types.Channel(id=10, title='Control', photo=types.ChatPhotoEmpty(),
                               date=None, megagroup=True, creator=True)
        full = SimpleNamespace(id=10, participants_count=1)
        adapter = TelethonAdapter(MembershipClient())
        await adapter.allowed_groups(7)
        self.assertTrue(await adapter.owner_only(-1000000000010, 77))
        for obj, field, value in ((full, 'participants_count', 2), (full, 'participants_count', None),
                                  (entity, 'username', 'public'), (entity, 'creator', False),
                                  (entity, 'left', True), (full, 'id', 11)):
            original = getattr(obj, field)
            setattr(obj, field, value)
            self.assertFalse(await adapter.owner_only(-1000000000010, 77), field)
            setattr(obj, field, original)

    async def test_basic_group_requires_complete_sole_owner_roster(self):
        from types import SimpleNamespace
        from telethon.tl import functions, types
        from telegram_integration.telegram import TelethonAdapter
        from test_telegram import Client

        class BasicClient(Client):
            async def get_input_entity(self, group):
                return types.InputPeerChat(10)

            async def get_entity(self, peer):
                return entity

            async def __call__(self, request):
                if isinstance(request, functions.messages.GetFullChatRequest):
                    return SimpleNamespace(full_chat=full, chats=[entity])
                return await super().__call__(request)

        entity = types.Chat(10, 'Control', types.ChatPhotoEmpty(), 1, None, 1, creator=True)
        full = SimpleNamespace(id=10, participants=types.ChatParticipants(
            10, [types.ChatParticipantCreator(77)], 1))
        client = BasicClient()
        client.filter.include_peers = [types.InputPeerChat(10)]
        adapter = TelethonAdapter(client)
        await adapter.allowed_groups(7)
        self.assertTrue(await adapter.owner_only(-10, 77))
        self.assertFalse(await adapter.owner_only(-10, 88))
        full.participants = types.ChatParticipantsForbidden(10)
        self.assertFalse(await adapter.owner_only(-10, 77))

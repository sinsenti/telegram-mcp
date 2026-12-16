import unittest
from unittest.mock import AsyncMock

import test_monitoring
from telegram_integration.application import Application
from telegram_integration.contracts import Message


class AuthorizationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUpBase = test_monitoring.MonitoringTests.asyncSetUp
    asyncTearDown = test_monitoring.MonitoringTests.asyncTearDown
    latest = test_monitoring.MonitoringTests.latest
    self_id = test_monitoring.MonitoringTests.self_id
    event = test_monitoring.MonitoringTests.event

    async def asyncSetUp(self):
        await self.asyncSetUpBase()
        async def message(group, identity):
            return Message(group, identity, '#codex write greeting', topic_id=2)
        self.telegram.message = message
        self.codex.account_identity = AsyncMock(return_value='user:original-user')
        await self.app.handle(dict(action='monitor_enable'))
        await self.event(101)
        await self.event(102)

    async def dispatch(self):
        return await self.app.handle(dict(action='dispatch_pending'))

    async def test_codex_expiry_keeps_order_until_original_account_returns(self):
        self.codex.account_identity.return_value = None
        paused = await self.dispatch()
        self.assertEqual(paused['status'], 'pending')
        self.assertIn('codex login', paused['reason'])
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertIn('codex login', status['sign_in_required']['codex'])
        from telegram_integration.health import read_health
        (self.root/'state.sqlite').symlink_to(self.root/'db')
        self.assertEqual(read_health(self.root)['sign_in_required'], status['sign_in_required'])
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram, self.codex, catalog=self.catalog)
        self.codex.account_identity.return_value = 'someone-else'
        changed = await self.dispatch()
        self.assertIn('original', changed['reason'])
        self.assertNotIn('someone-else', str(changed))
        self.assertFalse(self.codex.created)
        self.codex.account_identity.return_value = 'user:original-user'
        self.assertEqual((await self.dispatch())['message_id'], 101)
        self.assertEqual((await self.dispatch())['message_id'], 102)
        self.assertEqual((await self.dispatch())['status'], 'idle')
        self.assertEqual(len(self.codex.runs), 2)
        self.assertEqual(read_health(self.root)['sign_in_required'], {})

    async def test_invalid_telegram_session_then_changed_account_cannot_resume(self):
        from telethon.errors import SessionRevokedError
        self.telegram.self_id = AsyncMock(side_effect=SessionRevokedError(None))
        paused = await self.dispatch()
        self.assertIn('login-qr', paused['reason'])
        self.telegram.self_id = AsyncMock(return_value=78)
        self.assertIn('original', (await self.dispatch())['reason'])
        self.assertFalse(self.codex.runs)
        self.telegram.self_id = self.self_id
        self.telegram.allowed_groups = AsyncMock(return_value=set())
        await self.app.handle(dict(action='monitor_refresh'))
        self.telegram.allowed_groups.return_value = {10}
        current = await self.app.handle(dict(action='monitor_refresh'))
        self.assertEqual([r['status'] for r in current['requests']], ['paused', 'paused'])
        self.assertEqual((await self.dispatch())['status'], 'idle')
        self.assertFalse(self.codex.runs)

    async def test_codex_probe_reports_only_verified_expiration(self):
        import sys
        from telegram_integration.codex import CodexAppServer
        from test_codex import SERVER
        script = self.root/'account.py'
        script.write_text(SERVER.replace("Path('server.pid')", "Path(__file__).with_suffix('.pid')").replace('    result={}', '''
    result={}
    if method=='account/read':
        result={'requiresOpenaiAuth':True, 'account':None, 'userId':None}
        if sys.argv[-1]=='active':
            result.update(account={'type':'chatgpt','email':'private@example.com'},userId='original-user')
        elif sys.argv[-1]=='legacy':
            result.update(account={'type':'chatgpt','email':'private@example.com'})
        elif sys.argv[-1]=='offline':
            print(json.dumps({'id':m['id'],'error':{'message':'private timeout'}}), flush=True)
            continue
'''))
        for mode, expected in [('offline','unavailable'), ('expired','codex login')]:
            self.app.codex = CodexAppServer([sys.executable, str(script), mode])
            paused = await self.dispatch()
            self.assertEqual(paused['status'], 'pending')
            self.assertNotIn('private', str(paused))
            self.assertIn(expected, paused['reason'])
        self.app.codex = CodexAppServer([str(self.root/'missing-cli')])
        missing = await self.dispatch()
        self.assertIn('executable', missing['reason'])
        self.assertNotIn('login', missing['reason'])
        self.app.codex = CodexAppServer([sys.executable, str(script), 'active'])
        self.assertEqual(await self.app.codex.account_identity(), 'user:original-user')
        self.app.codex = CodexAppServer([sys.executable, str(script), 'legacy'])
        legacy = await self.app.codex.account_identity()
        self.assertNotIn('private', legacy)
        self.assertEqual(await self.app.codex.account_identity(), legacy)

    async def test_captured_request_waits_for_both_original_identities(self):
        import asyncio
        async def allowed(folder):
            if list((self.root/'tasks').glob('*/inputs-1.json')):
                raise asyncio.CancelledError()
            return {10}
        self.telegram.allowed_groups = allowed
        with self.assertRaises(asyncio.CancelledError):
            await self.dispatch()
        self.telegram.allowed_groups = AsyncMock(return_value={10})
        self.codex.account_identity.return_value = 'foreign-user'
        self.assertEqual((await self.app.handle(dict(action='recover')))['status'], 'blocked')
        self.assertFalse(self.codex.created)
        self.codex.account_identity.return_value = 'user:original-user'
        self.telegram.self_id = AsyncMock(return_value=78)
        self.assertEqual((await self.app.handle(dict(action='recover')))['status'], 'blocked')
        self.assertFalse(self.codex.created)
        self.telegram.self_id = self.self_id
        recovered = await self.app.handle(dict(action='recover'))
        self.assertEqual(recovered['tasks'][0]['message_id'], 101)
        self.assertEqual((await self.dispatch())['message_id'], 102)
        self.assertEqual(len(self.codex.runs), 2)

    async def test_revoked_during_dispatch_stops_listener_and_keeps_claim(self):
        import asyncio
        from telethon.errors import SessionRevokedError
        from telegram_integration.listener import listen
        from telegram_integration.reconnection import TelegramAuthorizationRequired
        from test_worker_recovery import Client
        self.telegram.message = AsyncMock(side_effect=SessionRevokedError(None))
        with self.assertRaises(TelegramAuthorizationRequired):
            await asyncio.wait_for(listen(self.app, Client()), 1)
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertIn('login-qr', status['sign_in_required']['telegram'])
        self.assertEqual([r['status'] for r in status['requests']], ['pending', 'pending'])

    async def test_structured_unauthorized_turn_preserves_intent_and_hides_detail(self):
        import sys
        from telegram_integration.codex import CodexAppServer
        from test_codex import SERVER
        script = self.root/'expired.py'
        script.write_text(SERVER.replace("Path('server.pid')", "Path(__file__).with_suffix('.pid')")
            .replace("'status':{'type':'idle'}", "'projectId':'server-help','status':{'type':'idle'}")
            .replace("    result={}", """    result={}
    if method=='account/read':
        result={'requiresOpenaiAuth':True, 'account':{'type':'chatgpt'}, 'userId':'original-user'}""")
            .replace("'turn':{'id':'turn-actual','status':'completed'}",
                     "'turn':{'id':'turn-actual','status':'failed','error':{'codexErrorInfo':'unauthorized','message':'private detail'}}"))
        self.app.codex = CodexAppServer([sys.executable, str(script), 'expired'])
        result = await self.dispatch()
        self.assertEqual(result.get('turn_id'), 'turn-actual', result)
        self.assertIn('codex login', result['reason'])
        self.assertNotIn('private detail', str(result))
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertIn('codex', status['sign_in_required'])
        self.assertEqual([r['status'] for r in status['requests']], ['uncertain', 'pending'])

    async def test_health_command_reports_sign_in_without_account_details(self):
        self.codex.account_identity.return_value = 'foreign-user'
        await self.dispatch()
        self.telegram.message = AsyncMock(return_value=Message(10, 103, '#health', topic_id=2))
        sent = []
        async def send(group, reply, text, topic):
            sent.append(text)
            return '203'
        self.telegram.send_text = send
        await self.app.handle(dict(action='telegram_event', kind='new_message', group_id=10,
                                   message_id=103, sender_id=77, account_id=77, text='#health'))
        self.assertIn('codex login', sent[0])
        self.assertNotIn('foreign-user', sent[0])

    async def test_auth_loss_after_trigger_before_task_binding_releases_only_that_claim(self):
        from telethon.errors import SessionRevokedError
        original = self.telegram.message
        self.telegram.message = AsyncMock(side_effect=[
            await original(10, 101), SessionRevokedError(None)])
        paused = await self.dispatch()
        self.assertIn('login-qr', paused['reason'])
        self.telegram.message = original
        self.assertEqual((await self.dispatch())['message_id'], 101)
        self.assertEqual((await self.dispatch())['message_id'], 102)
        self.assertEqual(len(self.codex.runs), 2)

    async def test_api_key_can_start_but_cannot_prove_ownership_after_expiry(self):
        import sys
        from telegram_integration.codex import CodexAppServer
        from test_codex import SERVER
        script = self.root/'api.py'
        script.write_text(SERVER.replace("Path('server.pid')", "Path(__file__).with_suffix('.pid')")
            .replace("    result={}", """    result={}
    if method=='account/read':
        result={'requiresOpenaiAuth':True, 'account':{'type':'apiKey'}, 'userId':None}"""))
        key = CodexAppServer([sys.executable, str(script), 'key'])
        await self.app.close()
        self.codex.account_identity = key.account_identity
        self.app = Application(self.root/'api-db', self.root/'api-tasks', self.telegram, self.codex, catalog=self.catalog)
        await self.app.handle(dict(action='configure', folder_id=8))
        await self.app.handle(dict(action='monitor_enable'))
        await self.event(101)
        await self.event(102)
        self.assertEqual((await self.dispatch())['status'], 'finished')
        self.codex.account_identity = AsyncMock(return_value=None)
        self.assertIn('codex login', (await self.dispatch())['reason'])
        self.codex.account_identity = key.account_identity
        self.assertIn('verify', (await self.dispatch())['reason'])
        self.assertEqual(len(self.codex.runs), 1)

    async def test_history_of_failed_auth_turn_is_terminal_after_renewal(self):
        import sys
        from telegram_integration.codex import CodexAppServer
        from test_codex_recovery import SERVER
        script = self.root/'history.py'
        script.write_text(SERVER.replace("'id':'wanted-turn','status':'completed'",
            "'id':'wanted-turn','status':'failed','error':{'codexErrorInfo':'unauthorized','message':'private detail'}"))
        adapter = CodexAppServer([sys.executable, str(script), 'expired'])
        observed = await adapter.observe_turn('known-chat', self.root, 'wanted-turn')
        self.assertEqual(observed.status, 'failed')
        self.assertNotIn('private detail', observed.reason)

    async def test_manual_followup_respects_both_pinned_owners(self):
        first = await self.dispatch()
        command = dict(action='followup', task_id=first['task_id'], message_id=102, group_id=10)
        self.codex.account_identity.return_value = 'another-person'
        self.assertEqual((await self.app.handle(command)).get('service'), 'codex')
        self.codex.account_identity.return_value = 'user:original-user'
        self.telegram.self_id = AsyncMock(return_value=78)
        for action in ['followup', 'reconcile_reports']:
            self.assertEqual((await self.app.handle(dict(command, action=action))).get('service'), 'telegram')
        self.assertEqual(len(self.codex.runs), 1)

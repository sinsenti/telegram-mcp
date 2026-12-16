"""Coexistence through the durable queue and an isolated stdio peer."""
import unittest

import test_monitoring
from telegram_integration.application import Application
from telegram_integration.contracts import Message


class DesktopQueueTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_monitoring.MonitoringTests.asyncSetUp
    asyncTearDown = test_monitoring.MonitoringTests.asyncTearDown
    self_id = test_monitoring.MonitoringTests.self_id
    latest = test_monitoring.MonitoringTests.latest
    event = test_monitoring.MonitoringTests.event

    async def dispatch(self):
        return await self.app.handle({'action': 'dispatch_pending'})

    async def prepare(self):
        async def message(group, identity):
            return Message(group, identity, '#codex write greeting', topic_id=2)
        self.telegram.message = message
        await self.app.handle({'action': 'monitor_enable'})
        await self.event(101)
        first = await self.dispatch()
        self.assertEqual(first['status'], 'finished', first)
        await self.event(102)
        return first

    async def reopen(self):
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog)

    async def test_desktop_active_to_idle_keeps_queue_chat_and_folder(self):
        first = await self.prepare()
        observe = self.codex.observe_chat

        async def active(chat, cwd):
            return dict(await observe(chat, cwd), status={'type': 'active', 'activeFlags': []})
        self.codex.observe_chat = active
        waiting = await self.dispatch()
        self.assertEqual(waiting['status'], 'busy', waiting)
        await self.reopen()
        queue = (await self.app.handle({'action': 'monitor_status'}))['requests']
        self.assertEqual([r['status'] for r in queue], ['finished', 'pending'])
        self.assertEqual(len(self.codex.runs), 1)
        self.codex.observe_chat = observe
        second = await self.dispatch()
        self.assertEqual(second['status'], 'finished', second)
        self.assertEqual((second['chat_id'], second['folder'], second['run']),
                         (first['chat_id'], first['folder'], 2))
        self.assertEqual(len(self.codex.runs), 2)

    def use_server(self, mode):
        import sys
        from test_codex import SERVER
        from telegram_integration.codex import CodexAppServer
        script = self.root/'peer.py'
        script.write_text(SERVER.replace('loaded=False', 'loaded=False\nchecked=False')
            .replace("Path('server.pid')", "Path(__file__).with_suffix('.pid')")
            .replace("elif method=='thread/resume':", """
    elif method=='thread/resume' and sys.argv[-1]=='writer':
        print(json.dumps({'id':m['id'],'error':{'message':'thread chat-actual already has an active writer'}}),flush=True)
        continue
    elif method=='thread/resume':""")
            .replace("elif method=='thread/turns/list':", """
    elif method=='account/read':
        result={'account':{'type':'chatgpt'}, 'userId':'desktop-owner'}
    elif method=='thread/read':
        active=checked and sys.argv[-1]=='competing'
        result={'thread':{'id':'chat-actual','cwd':str(Path.cwd()),'projectId':'server-help',
                          'status':{'type':'active' if active else 'idle'}}}
        if sys.argv[-1]=='writer': result['thread']['status']={'type':'notLoaded'}
        if checked and sys.argv[-1]=='moved':
            result['thread']['projectId']='elsewhere'
    elif method=='thread/turns/list':
        checked=True""")
            .replace("rollout.write_text('materialized')", """
        with Path('starts').open('a') as f: f.write(p['clientUserMessageId']+'\\n')
        if checked and sys.argv[-1]=='rejected':
            print(json.dumps({'id':m['id'],'error':{'code':-32600,'message':'thread already active'}}),flush=True)
            continue
        if checked and sys.argv[-1]=='lost':
            print(json.dumps({'id':m['id'],'result':{'turn':{'id':'accepted','status':'inProgress'}}}),flush=True)
            sys.exit(0)
        rollout.write_text('materialized')"""))
        self.codex = CodexAppServer([sys.executable, str(script), mode], timeout=3)
        self.app.codex = self.codex

    async def test_competing_start_after_history_waits_without_recapturing(self):
        self.use_server('competing')
        await self.assert_waits_for_chat()

    async def test_writer_conflict_on_resume_waits_until_released(self):
        self.use_server('writer')
        await self.assert_waits_for_chat()

    async def assert_waits_for_chat(self):
        first = await self.prepare()
        waiting = await self.dispatch()
        self.assertEqual(waiting['status'], 'busy', waiting)
        self.assertNotIn('chat-actual', waiting['reason'])
        self.assertEqual(len((self.project/'starts').read_text().splitlines()), 1)
        await self.reopen()
        await self.app.handle({'action': 'recover'})
        self.assertEqual((await self.dispatch())['status'], 'busy')
        self.use_server('idle')
        second = await self.dispatch()
        self.assertEqual(second['status'], 'finished', second)
        self.assertEqual((second['chat_id'], second['folder'], second['run']),
                         (first['chat_id'], first['folder'], 2))
        self.assertEqual(len((self.project/'starts').read_text().splitlines()), 2)

    async def test_changed_placement_at_start_does_not_send_turn(self):
        self.use_server('moved')
        await self.prepare()
        result = await self.dispatch()
        self.assertEqual(result['status'], 'blocked')
        self.assertNotEqual(result.get('phase'), 'executing')
        self.assertEqual(len((self.project/'starts').read_text().splitlines()), 1)

    async def test_server_exit_after_acceptance_preserves_uncertain_turn(self):
        self.use_server('lost')
        await self.prepare()
        result = await self.dispatch()
        self.assertEqual(result['turn_id'], 'accepted')
        self.assertIn('disconnected', result['reason'])
        await self.assert_uncertain()

    async def test_start_rpc_conflict_is_never_blindly_resubmitted(self):
        self.use_server('rejected')
        await self.prepare()
        result = await self.dispatch()
        self.assertIn('inspect', result['reason'].lower())
        await self.assert_uncertain()

    async def assert_uncertain(self):
        await self.reopen()
        queue = (await self.app.handle({'action': 'monitor_status'}))['requests']
        self.assertEqual(queue[-1]['status'], 'uncertain')
        await self.app.handle({'action': 'recover'})
        await self.dispatch()
        self.assertEqual(len((self.project/'starts').read_text().splitlines()), 2)

    async def test_withdrawing_waiting_input_releases_chat_for_fresh_work(self):
        self.use_server('competing')
        first = await self.prepare()
        self.assertEqual((await self.dispatch())['status'], 'busy')
        async def message(group, identity):
            return Message(group, identity, 'withdrawn' if identity == 102 else '#codex fresh', topic_id=2)
        self.telegram.message = message
        self.use_server('idle')
        self.assertEqual((await self.dispatch())['status'], 'cancelled')
        await self.reopen()
        await self.app.handle({'action': 'recover'})
        await self.event(103)
        fresh = await self.dispatch()
        self.assertEqual(fresh['status'], 'finished', fresh)
        self.assertEqual(fresh['folder'], first['folder'])
        self.assertEqual(len((self.project/'starts').read_text().splitlines()), 2)

    async def test_cancel_captured_wait_survives_recovery(self):
        from datetime import datetime, timezone
        self.use_server('competing')
        first = await self.prepare()
        self.assertEqual((await self.dispatch())['status'], 'busy')
        original = self.telegram.message

        async def message(group, identity):
            if identity == 103:
                return Message(group, identity, '#cancel', topic_id=2, reply_to_id=102)
            return await original(group, identity)
        self.telegram.message = message
        await self.app.handle(dict(action='telegram_event', kind='new_message', group_id=10,
                                   message_id=103, text='#cancel', account_id=77, sender_id=77,
                                   created_at=datetime.now(timezone.utc).isoformat()))
        self.use_server('idle')
        await self.reopen()
        await self.app.handle({'action': 'recover'})
        self.assertEqual((await self.dispatch())['status'], 'idle')
        task = await self.app.handle({'action': 'status', 'task_id': first['task_id']})
        self.assertEqual(task['status'], 'cancelled')
        await self.event(104)
        self.assertEqual((await self.dispatch())['status'], 'finished')
        self.assertEqual(len((self.project/'starts').read_text().splitlines()), 2)

    async def test_authorization_lost_while_resuming_desktop_wait(self):
        from telegram_integration.authorization import CodexAuthorizationRequired
        await self.prepare()
        from telegram_integration.contracts import ChatBusy

        async def busy(*args, **kwargs):
            raise ChatBusy('Desktop active')

        async def expire(*args, **kwargs):
            await kwargs['on_turn_accepted']('known')
            raise CodexAuthorizationRequired()

        self.codex.run = busy
        self.assertEqual((await self.dispatch())['status'], 'busy')
        self.codex.run = expire
        await self.dispatch()
        report = await self.app.handle({'action': 'monitor_status'})
        self.assertIn('codex', report['sign_in_required'])
        task = await self.app.handle(dict(action='status', task_id=report['requests'][-1]['task_id']))
        self.assertEqual(task['turn_id'], 'known')

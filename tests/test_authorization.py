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
        self.codex.account_identity = AsyncMock(return_value='original-user')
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
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram, self.codex, catalog=self.catalog)
        self.codex.account_identity.return_value = 'someone-else'
        changed = await self.dispatch()
        self.assertIn('original', changed['reason'])
        self.assertNotIn('someone-else', str(changed))
        self.assertFalse(self.codex.created)
        self.codex.account_identity.return_value = 'original-user'
        self.assertEqual((await self.dispatch())['message_id'], 101)
        self.assertEqual((await self.dispatch())['message_id'], 102)
        self.assertEqual((await self.dispatch())['status'], 'idle')
        self.assertEqual(len(self.codex.runs), 2)

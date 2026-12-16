import asyncio
import contextlib
import fcntl
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from telegram_integration import cli


class LocalHealth(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.local = self.root / '.local'

    def test_health_before_launch_needs_no_credentials_and_creates_nothing(self):
        output = io.StringIO()
        with patch('sys.argv', ['telegram-codex', '--root', str(self.root), 'health']), \
                patch.dict('os.environ', {}, clear=True), contextlib.redirect_stdout(output):
            cli.main()
        report = json.loads(output.getvalue())
        self.assertEqual(report['listener'], 'stopped')
        self.assertEqual(report['connection'], 'disconnected')
        self.assertEqual(report['authorization'], 'unknown')
        self.assertIsNone(report['last_sync'])
        self.assertFalse(self.local.exists())

    def owner(self):
        self.local.mkdir()
        lock = (self.local / 'listener.lock').open('w')
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock

    def test_stale_and_stopped_listener_never_inherit_success(self):
        from telegram_integration.health import ListenerHealth, read_health
        lock = self.owner()
        with patch.dict('os.environ', {'PATH': ''}):
            monitor = ListenerHealth(self.local, clock=lambda: 100)
            monitor.connection(True, True)
            monitor.synced()
            report = read_health(self.local, now=101)
        self.assertEqual(report['listener'], 'running')
        self.assertEqual(report['connection'], 'connected')
        self.assertEqual(report['authorization'], 'authorized')
        self.assertEqual(report['codex'], 'unavailable')
        stale = read_health(self.local, now=220)
        self.assertEqual(stale['snapshot'], 'stale')
        self.assertEqual(stale['connection'], 'unknown')
        self.assertEqual(stale['authorization'], 'unknown')
        self.assertEqual(stale['dispatch'], 'unknown')
        lock.close()
        stopped = read_health(self.local, now=101)
        self.assertEqual(stopped['listener'], 'stopped')
        self.assertEqual(stopped['last_sync'], 100)
        self.assertEqual(stopped['connection'], 'disconnected')

    async def test_minute_checks_distinguish_owned_turn_from_stalled_worker(self):
        from telegram_integration.health import ListenerHealth, read_health
        from telegram_integration.listener import listen

        self.owner()
        now = 100
        reports = []
        started = asyncio.Event()
        done = asyncio.Event()

        async def tick(seconds):
            nonlocal now
            await started.wait()
            if len(reports) == 3:
                done.set()
                await asyncio.Future()
            now += seconds
            reports.append((seconds, read_health(self.local, now=now)))

        class Client:
            async def self_id(self): return 77
            def add_event_handler(self, *args): pass
            def remove_event_handler(self, *args): pass
            async def catch_up(self): pass
            async def run_until_disconnected(self): await done.wait()

        class App:
            telegram = Client()
            codex = type('Codex', (), {'active_turn': True})()

            async def handle(self, command):
                if command['action'] == 'dispatch_pending':
                    started.set()
                    await asyncio.Future()
                return {'status': 'caught_up' if command['action'] == 'monitor_catch_up' else 'monitoring'}

        monitor = ListenerHealth(self.local, clock=lambda: now, sleep=tick)
        watcher = asyncio.create_task(monitor.watch())
        try:
            await asyncio.wait_for(listen(App(), Client(), health=monitor), 1)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        self.assertEqual([delay for delay, _ in reports], [60, 60, 60])
        # Each wait observes the preceding completed check.
        self.assertEqual(reports[1][1]['refresh'], 'active')
        self.assertEqual(reports[2][1]['refresh'], 'stalled')
        self.assertEqual(reports[2][1]['dispatch'], 'active_turn')
        self.assertEqual(reports[2][1]['last_sync'], 100)

    async def test_stopped_health_reports_frozen_delivery_without_recovering_it(self):
        from telegram_integration.application import Application
        from telegram_integration.health import read_health
        from tests.test_application import Codex
        from tests.test_report_recovery import DurableTelegram

        self.local.mkdir()
        telegram, codex = DurableTelegram(), Codex()
        app = Application(self.local / 'state.sqlite', self.local / 'tasks', telegram, codex)
        await app.handle(dict(action='configure', folder_id=7))
        result = await app.handle(dict(action='task', destination='test', group_id=10, message_id=42))
        await app.close()
        self.assertEqual(result['phase'], 'reporting')
        before = dict(telegram.remote)
        report = read_health(self.local)
        self.assertEqual(report['recovery_blockers'], {'delivery': 1})
        self.assertEqual(telegram.remote, before)
        self.assertEqual(len(codex.runs), 1)
        self.assertNotIn(result['task_id'], json.dumps(report))

    async def test_listener_reports_authorization_while_it_holds_ownership(self):
        from types import SimpleNamespace
        from telegram_integration.health import read_health
        from telegram_integration.listener import run

        observations = []
        local = self.local

        class Client:
            async def connect(self): pass
            async def is_user_authorized(self): return False
            async def disconnect(self):
                observations.append(read_health(local))

        with patch.dict('os.environ', TELEGRAM_API_ID='1', TELEGRAM_API_HASH='fixture'), \
                patch('telegram_integration.listener.TelegramClient', return_value=Client()), \
                self.assertRaises(ValueError):
            await run(SimpleNamespace(state_directory=local))
        self.assertEqual(observations[0]['authorization'], 'unauthorized')
        self.assertEqual(read_health(local)['listener'], 'stopped')

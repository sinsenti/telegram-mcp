import asyncio
import fcntl
import unittest

import test_monitoring
from telegram_integration.contracts import Message
from telegram_integration.diagnostics import Diagnostics
from telegram_integration.health import ListenerHealth, read_health
from telegram_integration.listener import listen


class Client:
    def add_event_handler(self, *args): pass
    def remove_event_handler(self, *args): pass
    async def catch_up(self): pass
    async def run_until_disconnected(self): await asyncio.Future()


class WorkerRecovery(unittest.IsolatedAsyncioTestCase):
    self_id = test_monitoring.MonitoringTests.self_id
    latest = test_monitoring.MonitoringTests.latest

    async def asyncSetUp(self):
        await test_monitoring.MonitoringTests.asyncSetUp(self)
        self.addAsyncCleanup(test_monitoring.MonitoringTests.asyncTearDown, self)
        lock = (self.root / 'listener.lock').open('w')
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.now = 100
        self.ticks = asyncio.Queue()

        async def tick(seconds):
            await self.ticks.get()
            self.now += seconds

        self.health = ListenerHealth(self.root, clock=lambda: self.now, sleep=tick)
        self.health.connection(True, True)

        async def page(group, after, limit):
            if after >= 101:
                return []
            return [dict(kind='history_message', group_id=group, message_id=101, sender_id=77,
                         text='#codex greeting', created_at='2026-01-02T00:00:00+00:00',
                         edited=False, forwarded=False)]

        self.telegram.history_page = page
        self.telegram.message = self.message

    async def message(self, group, identity):
        return Message(group, identity, '#codex greeting', topic_id=2)

    def start(self, **options):
        tasks = [asyncio.create_task(self.health.watch()),
                 asyncio.create_task(listen(self.app, Client(), health=self.health, **options))]

        async def stop():
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        self.addAsyncCleanup(stop)

    async def check(self):
        self.ticks.put_nowait(None)
        await asyncio.sleep(0)
        return read_health(self.root, now=self.now)

    async def test_dispatch_exit_releases_queued_request_once(self):
        failed = asyncio.Event()

        async def lose_read(group, identity):
            self.telegram.message = self.message
            failed.set()
            raise asyncio.CancelledError

        self.telegram.message = lose_read
        self.start()
        await asyncio.wait_for(failed.wait(), 1)
        report = await self.check()
        self.assertEqual((report['dispatch'], report['refresh']), ('exited', 'active'))
        await self.finished()

    async def finished(self):
        async with asyncio.timeout(1):
            while True:
                status = await self.app.handle(dict(action='monitor_status'))
                if [r['status'] for r in status['requests']] == ['finished']:
                    break
                await asyncio.sleep(0)
        self.assertEqual(len(self.codex.runs), 1)

    async def test_stalled_dispatch_waits_for_cleanup_before_replacement(self):
        started = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()

        async def stalled(group, identity):
            self.telegram.message = self.message
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()

        self.telegram.message = stalled
        self.start()
        self.addCleanup(release.set)
        await asyncio.wait_for(started.wait(), 1)
        self.assertEqual((await self.check())['dispatch'], 'active')
        self.assertEqual((await self.check())['dispatch'], 'stalled')
        await asyncio.wait_for(cleaning.wait(), 1)
        self.assertEqual((await self.check())['dispatch'], 'stalled')
        await asyncio.sleep(0)
        self.assertFalse(self.codex.runs)
        release.set()
        await asyncio.sleep(0)
        await self.check()
        await self.finished()

    async def test_refresh_exit_and_stall_resume_discovery_during_healthy_turn(self):
        started = asyncio.Event()
        release = asyncio.Event()
        runs = []
        original_run = self.codex.run

        async def hold(*args, **kwargs):
            runs.append(True)
            self.codex.active_turn = True
            started.set()
            try:
                await release.wait()
                return await original_run(*args, **kwargs)
            finally:
                self.codex.active_turn = False

        self.codex.run = hold
        history = self.telegram.history_page
        failed = asyncio.Event()
        stalled = asyncio.Event()
        discovered = asyncio.Event()

        async def page(group, after, limit):
            if after < 101:
                return await history(group, after, limit)
            if not failed.is_set():
                failed.set()
                raise asyncio.CancelledError
            if not stalled.is_set():
                stalled.set()
                await asyncio.Future()
            discovered.set()
            return [dict(kind='history_message', group_id=group, message_id=102, sender_id=77,
                         text='#codex greeting', created_at='2026-01-02T00:01:00+00:00',
                         edited=False, forwarded=False)] if after == 101 else []

        self.telegram.history_page = page

        async def sleep(seconds):
            if seconds < 30:
                await asyncio.sleep(0)  # Keep the idle dispatchers polling.
                return
            if seconds == 30 and not discovered.is_set():
                await started.wait()
                return
            await asyncio.Future()

        self.start(sleep=sleep, sync_references=False, diagnostics=Diagnostics(self.root))
        await asyncio.wait_for(failed.wait(), 1)
        self.assertEqual((await self.check())['refresh'], 'exited')
        await asyncio.wait_for(stalled.wait(), 1)
        for expected in ('active', 'stalled'):
            report = await self.check()
            self.assertEqual((report['dispatch'], report['refresh']), ('active_turn', expected))
        self.assertEqual(report['worker_attention'], ['refresh'])
        self.assertIn("refresh_worker failed", (self.root / "logs/listener.log").read_text())
        await asyncio.sleep(0)
        await self.check()
        await asyncio.wait_for(discovered.wait(), 1)
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertEqual([r['status'] for r in status['requests']], ['running', 'pending'])
        self.assertEqual(len(runs), 1)
        self.assertTrue(self.codex.active_turn)
        release.set()

    async def test_startup_recovery_turn_keeps_supervision_and_refresh_active(self):
        await self.app.handle({'action': 'monitor_enable'})
        await self.app.handle({'action': 'monitor_catch_up'})
        allowed = self.telegram.allowed_groups

        async def crash(folder):
            if list((self.root/'tasks').glob('*/inputs-1.json')):
                raise asyncio.CancelledError
            return await allowed(folder)

        self.telegram.allowed_groups = crash
        with self.assertRaises(asyncio.CancelledError):
            await self.app.handle({'action': 'dispatch_pending'})
        self.telegram.allowed_groups = allowed
        started = asyncio.Event()
        refreshed = asyncio.Event()

        async def hold(*args, **kwargs):
            self.codex.active_turn = True
            started.set()
            await asyncio.Future()

        async def sleep(seconds):
            if seconds == 30:
                refreshed.set()
            await asyncio.Future()

        self.codex.run = hold
        self.start(sleep=sleep)
        await asyncio.wait_for(started.wait(), 1)
        report = await self.check()
        self.assertEqual((report['dispatch'], report['refresh']), ('active_turn', 'active'))
        self.assertTrue(refreshed.is_set())
        # Recovery may outlast several watchdog intervals. Dispatchers waiting
        # on startup are healthy without polling the queue.
        await self.check()
        report = await self.check()
        self.assertNotIn('dispatch', report['worker_attention'])

    async def test_persistent_history_failure_escalates_without_a_worker_exit(self):
        passes = asyncio.Queue()
        attempts = 0

        async def offline(group, after, size):
            nonlocal attempts
            attempts += 1
            if attempts in (2, 3):
                raise TimeoutError('private failure')
            return []

        async def sleep(seconds):
            if seconds != 30:
                await asyncio.Future()
            await passes.put(True)
            await advance.get()

        advance = asyncio.Queue()
        self.telegram.history_page = offline
        self.start(sleep=sleep, sync_references=False)
        await asyncio.wait_for(passes.get(), 1)
        for expected in [[], ['refresh'], []]:
            advance.put_nowait(True)
            await asyncio.wait_for(passes.get(), 1)
            report = await self.check()
            self.assertEqual('refresh' in report['worker_attention'], bool(expected))
            if expected:
                self.assertEqual(report['last_sync'], 100)

    async def test_spare_dispatch_waits_for_startup_recovery(self):
        from telegram_integration.contracts import RunResult, TurnObservation

        async def lost(*args, on_turn_accepted, **kwargs):
            await on_turn_accepted('known')
            raise asyncio.CancelledError

        await self.app.handle(dict(action='monitor_enable'))
        await self.app.handle(dict(action='monitor_catch_up'))
        self.codex.run = lost
        with self.assertRaises(asyncio.CancelledError):
            await self.app.handle(dict(action='dispatch_pending'))

        async def allowed(folder):
            return {10, 11}

        self.telegram.allowed_groups = allowed
        observing = asyncio.Event()
        resume = asyncio.Event()
        next_read = asyncio.Event()

        async def observe(*args):
            observing.set()
            await resume.wait()
            return TurnObservation('known', 'completed', RunResult('Done', 'Recovered', 'known'))

        async def message(group, identity):
            if group == 11:
                next_read.set()
            return await self.message(group, identity)

        self.codex.observe_turn = observe
        self.telegram.message = message
        self.start()
        await asyncio.wait_for(observing.wait(), 2)
        await self.check()
        self.assertFalse(next_read.is_set(), 'Pending request read before recovery completed')
        resume.set()
        await asyncio.wait_for(next_read.wait(), 2)

    async def test_live_turn_does_not_mask_stalled_sibling_dispatch(self):
        from telegram_integration.application import Application

        (self.root/'parallelism.json').write_text('{"max_concurrent_tasks":2}')
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, self.catalog)
        running = asyncio.Event()
        stalled = asyncio.Event()
        cancelled = asyncio.Event()
        replaced = asyncio.Event()

        async def hold(*args, on_turn_accepted, **kwargs):
            owner = asyncio.current_task()
            self.codex.active_turn = True
            self.codex.turn_active_for = lambda worker: worker is owner
            await on_turn_accepted('owned')
            running.set()
            await asyncio.Future()

        async def allowed(folder):
            return {10, 11}

        async def message(group, identity):
            if group == 11:
                if stalled.is_set():
                    replaced.set()
                else:
                    stalled.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()
            return await self.message(group, identity)

        self.codex.run = hold
        self.telegram.allowed_groups = allowed
        self.telegram.message = message
        self.start()
        async with asyncio.timeout(2):
            await running.wait()
            await stalled.wait()
            await self.check()
            report = await self.check()
            self.assertEqual((report['codex'], report['dispatch']), ('active', 'stalled'))
            await asyncio.sleep(0)
            self.assertTrue(cancelled.is_set())
            await self.check()
            await replaced.wait()
            status = await self.app.handle(dict(action='monitor_status'))
            self.assertEqual(status['requests'][0]['status'], 'running')

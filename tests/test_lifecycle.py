"""Exercise the installed CLI in isolated processes with offline adapters."""
import asyncio
import os
import pty
import re
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from telegram_integration.application import Application
from telegram_integration.health import read_health
from test_routing import Telegram, Codex


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.local = self.root / '.local'
        self.local.mkdir(mode=0o700)
        (self.local / 'telegram.session').touch()
        (self.root / '.env').write_text('TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=test\n')
        self.env = dict(PYTHONPATH=os.pathsep.join(map(str, [
            Path(__file__).parent.resolve() / 'fixtures' / 'offline_listener',
            Path(__file__).parent.resolve(), Path(__file__).resolve().parents[1]
        ])), HOME=str(self.root), PATH='/nonexistent')
        asyncio.run(self.command('configure', folder_id=8))
        self.addCleanup(self.cli, 'stop', check=False)

    async def command(self, action, **kwargs):
        app = Application(self.local / 'state.sqlite', self.local / 'tasks', Telegram(), Codex())
        try:
            return await app.handle(dict(action=action, **kwargs))
        finally:
            await app.close()

    def cli(self, mode, check=True):
        result = subprocess.run([sys.executable, '-m', 'telegram_integration.cli', mode],
                                cwd=self.root, env=self.env, start_new_session=True,
                                capture_output=True, timeout=10, text=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def wait_for(self, name):
        deadline = time.monotonic() + 5
        while not (self.root / name).exists() or not (self.root / name).stat().st_size:
            if time.monotonic() >= deadline:
                self.fail(f'Timed out waiting for {name}')
            time.sleep(.025)
        return (self.root / name).read_text()

    def test_detaches_and_retains_one_owner_after_launcher_exits(self):
        master, slave = pty.openpty()
        try:
            # Give the launcher its own controlling terminal. Closing the
            # terminal must neither terminate nor strand the background owner.
            result = subprocess.run([
                sys.executable, '-c',
                'import fcntl, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); '
                'from telegram_integration.cli import main; main()', 'start'
            ], cwd=self.root, env=self.env, start_new_session=True, stdin=slave,
               capture_output=True, timeout=10, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('started', result.stdout)
        finally:
            os.close(slave)
            os.close(master)
        pid, sid = self.wait_for('connected').split()
        self.assertEqual(pid, sid)
        (self.root / '.env').unlink()
        self.assertIn('already', self.cli('start'))
        self.assertEqual((self.root / 'connected').read_text().split(), [pid, sid])

    def test_stop_preserves_active_turn_and_queue_without_credentials(self):
        (self.root / 'work').touch()
        self.cli('start')
        pid, _ = self.wait_for('connected').split()
        self.wait_for('turns')
        (self.root / '.env').unlink()
        self.assertIn('stopped', self.cli('stop'))
        self.assertEqual(self.wait_for('disconnected'), pid)
        requests = asyncio.run(self.command('monitor_status'))['requests']
        self.assertEqual([(r['message_id'], r['status']) for r in requests],
                         [(101, 'running'), (102, 'pending')])
        task = asyncio.run(self.command('status', task_id=requests[0]['task_id']))
        self.assertEqual((task['phase'], task['turn_id']), ('executing', 'turn-1'))

    def test_restart_reconciles_exact_work_before_dispatch(self):
        (self.root / 'work').touch()
        self.cli('start')
        self.wait_for('turns')
        first, _ = self.wait_for('connected').split()
        before = asyncio.run(self.command('monitor_status'))['requests']
        self.assertIn('started', self.cli('restart'))
        self.assertEqual(self.wait_for('disconnected'), first)
        self.assertEqual(self.wait_for('observed'), 'actual-chat turn-1')
        self.assertNotEqual(self.wait_for('connected').split()[0], first)
        self.cli('stop')
        after = asyncio.run(self.command('monitor_status'))['requests']
        self.assertEqual([(r['sequence'], r['task_id']) for r in before],
                         [(r['sequence'], r['task_id']) for r in after])
        self.assertEqual(after[1]['status'], 'pending')
        self.assertEqual(self.wait_for('turns'), 'turn-1\n')

    def test_killed_listener_reconciles_active_turn_once(self):
        (self.root / 'work').touch()
        self.cli('start')
        self.wait_for('turns')
        first, _ = self.wait_for('connected').split()
        os.kill(int(first), signal.SIGKILL)
        self.assertEqual(self.wait_for('observed'), 'actual-chat turn-1')
        self.assertNotEqual(self.wait_for('connected').split()[0], first)
        self.assertIn('already', self.cli('start'))
        self.cli('stop')
        self.assertEqual(self.wait_for('turns'), 'turn-1\n')

    def wait_for_supervisor(self, state):
        deadline = time.monotonic() + 5
        while read_health(self.local)['supervisor'] != state:
            if time.monotonic() >= deadline:
                self.fail(f'Timed out waiting for {state}')
            time.sleep(.025)

    def test_shutdown_stops_listener_and_ends_session(self):
        started = self.cli('start')
        pid, _ = self.wait_for('connected').split()
        os.kill(int(re.search(r'PID (\d+)', started)[1]), signal.SIGTERM)
        self.assertEqual(self.wait_for('disconnected'), pid)
        self.wait_for_supervisor('stopped')
        self.assertIn('already stopped', self.cli('stop'))

    def test_stop_during_backoff_prevents_relaunch(self):
        self.cli('start')
        pid, _ = self.wait_for('connected').split()
        os.kill(int(pid), signal.SIGKILL)
        self.wait_for_supervisor('backoff')
        self.assertIn('stopped', self.cli('stop'))
        self.assertEqual(read_health(self.local)['supervisor'], 'stopped')
        self.assertEqual(self.wait_for('connected').split()[0], pid)

    def test_restart_clears_previous_crash_diagnostics_at_launch(self):
        self.cli('start')
        pid, _ = self.wait_for('connected').split()
        os.kill(int(pid), signal.SIGKILL)
        self.wait_for_supervisor('backoff')
        self.cli('restart')
        self.assertEqual(read_health(self.local)['crash_count'], 0)


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_crashes_back_off_until_stable_and_report_persistent_failure(self):
        import fcntl
        from telegram_integration.lifecycle import supervise

        now = 0
        delays = []
        reports = []
        alerts = []

        async def notify(text):
            alerts.append(text)
            return True

        async def worker(local, debug, stop):
            nonlocal now
            now += 600 if len(delays) == 4 else 1
            return -signal.SIGKILL

        async def sleep(seconds):
            nonlocal now
            delays.append(seconds)
            reports.append(read_health(local))
            now += seconds
            if len(delays) == 5:
                os.write(writer, b'S')
                await asyncio.Future()

        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            self.addCleanup(os.close, writer)
            with (local / 'session.lock').open('w') as session:
                fcntl.flock(session, fcntl.LOCK_EX)
                await asyncio.wait_for(supervise(local, False, reader, worker=worker,
                                                 clock=lambda: now, sleep=sleep, notify=notify), 2)
            self.assertEqual(len(alerts), 1)
            self.assertIn('crash', alerts[0])
            self.assertIn('telegram-codex logs', alerts[0])
            self.assertEqual(delays, [1, 2, 4, 8, 1])
            self.assertEqual([r['supervisor'] for r in reports],
                             ['backoff', 'backoff', 'crash_loop', 'crash_loop', 'backoff'])
            self.assertEqual([r['crash_count'] for r in reports], [1, 2, 3, 4, 1])
            self.assertEqual(read_health(local)['supervisor'], 'stopped')

    async def test_stop_queued_during_startup_prevents_first_launch(self):
        from telegram_integration.lifecycle import supervise

        async def worker(*args):
            self.fail('Launched despite a pending stop')

        with tempfile.TemporaryDirectory() as directory:
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            self.addCleanup(os.close, writer)
            os.write(writer, b'S')
            await supervise(Path(directory), False, reader, worker=worker)

    async def test_authorization_exit_explains_local_sign_in_without_restart(self):
        from telegram_integration.lifecycle import supervise
        notices = []

        async def worker(*args):
            return os.EX_NOPERM

        async def notify(text):
            notices.append(text)
            return False  # No desktop daemon

        with tempfile.TemporaryDirectory() as directory:
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            self.addCleanup(os.close, writer)
            await asyncio.wait_for(supervise(Path(directory), False, reader, worker=worker,
                                             notify=notify), 1)
        self.assertEqual(len(notices), 1)
        self.assertIn('login-qr', notices[0])

    async def test_supervisor_reports_worker_failure_when_telegram_unavailable(self):
        import fcntl
        from telegram_integration.health import ListenerHealth
        from telegram_integration.lifecycle import supervise
        notices = []
        ticks = asyncio.Queue()
        done = asyncio.Event()

        async def worker(local, debug, stop):
            health = ListenerHealth(local)
            health.connection(False)
            failed = asyncio.create_task(asyncio.sleep(0))
            await failed
            health.workers_started(None, dispatch=failed)
            health.check(periodic=True)
            health.check(periodic=True)
            ticks.put_nowait(1)
            ticks.put_nowait(2)
            await done.wait()
            stop.set()

        async def poll(seconds):
            if ticks.empty() and notices:
                done.set()
            await ticks.get()

        async def notify(text):
            notices.append(text)
            return True

        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            self.addCleanup(os.close, writer)
            with (local / 'listener.lock').open('w') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                await asyncio.wait_for(supervise(local, False, reader, worker=worker,
                                                 notify=notify, poll=poll), 1)
        self.assertEqual(len(notices), 1)
        self.assertIn('dispatch worker', notices[0])

    async def test_desktop_notifier_does_not_inherit_listener_credentials(self):
        from unittest.mock import patch
        from telegram_integration.lifecycle import supervise

        async def worker(*args):
            return os.EX_NOPERM

        with tempfile.TemporaryDirectory() as directory:
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            self.addCleanup(os.close, writer)
            with patch.dict(os.environ, TELEGRAM_API_HASH='secret'), patch('subprocess.run') as run:
                run.side_effect = FileNotFoundError('notify-send')
                await supervise(Path(directory), False, reader, worker=worker)
            self.assertIn('notify-send', run.call_args.args[0])
            self.assertNotIn('secret', str(run.call_args.args))
            self.assertNotIn('TELEGRAM_API_HASH', run.call_args.kwargs['env'])

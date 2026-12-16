"""Exercise the installed CLI in isolated processes with offline adapters."""
import asyncio
import os
import pty
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from telegram_integration.application import Application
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

import select
import subprocess
import sys
import gzip
import os
import time
import asyncio
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from telegram_integration.cli import main
from telegram_integration.listener import listen
from telegram_integration.diagnostics import Diagnostics


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.local = self.root / '.local'
        self.logs = self.local / 'logs'

    def test_listener_only_records_known_operational_fields_even_in_debug(self):
        private = dict(reason='secret-token', folder='/home/owner/private-project',
                       message='telegram-text', attachment='private.pdf', prompt='instructions',
                       response='assistant-answer', account_id=12345678)
        app, client = AsyncMock(), AsyncMock()
        client.add_event_handler = client.remove_event_handler = lambda *args: None

        async def handle(command):
            status = {'monitor_enable':'monitoring','monitor_catch_up':'caught_up',
                      'recover':'secret-token'}.get(command['action'], 'idle')
            return dict(private, status=status)

        app.handle = handle
        output = StringIO()
        for debug in (False, True, False):
            with redirect_stdout(output), redirect_stderr(output):
                diagnostics = Diagnostics(self.local, debug=debug)
                asyncio.run(listen(app, client, diagnostics=diagnostics))
            log = self.logs / 'listener.log'
            text = log.read_text()
            self.assertEqual(self.logs.stat().st_mode & 0o777, 0o700)
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            self.assertIn('INFO monitor_enable monitoring', text)
            self.assertIn('recover unknown', text)
            self.assertEqual('DEBUG' in text, debug)
            for value in private.values():
                self.assertNotIn(str(value), text + output.getvalue())
            log.unlink()

    def test_rolls_completed_days_and_full_files_into_private_gzip_archives(self):
        diagnostics = Diagnostics(self.local)
        log = self.logs / 'listener.log'
        diagnostics.record('recover', {'status':'finished'})
        previous = log.read_bytes()
        yesterday = time.time() - 86400
        os.utime(log, (yesterday, yesterday))
        diagnostics.record('recover', {'status':'blocked'})
        archives = list(self.logs.glob('*.gz'))
        self.assertEqual(len(archives), 1)
        self.assertEqual(gzip.decompress(archives[0].read_bytes()), previous)
        self.assertEqual(archives[0].stat().st_mode & 0o777, 0o600)
        with log.open('ab') as stream:
            stream.truncate(10_000_000 - 1)
        diagnostics.record('recover', {'status':'finished'})
        self.assertEqual(len(list(self.logs.glob('*.gz'))), 2)
        self.assertEqual(len(log.read_bytes().splitlines()), 1)

    def test_restart_prunes_expired_and_oldest_first_including_active_size(self):
        diagnostics = Diagnostics(self.local)
        diagnostics.record('recover', {'status':'finished'})
        archives = []
        for age in [15, 13, 1]:
            archive = self.logs / f'listener-{age}.log.gz'
            with archive.open('wb') as stream:
                stream.truncate(50_000_000)
            modified = time.time() - age * 86400
            os.utime(archive, (modified, modified))
            archives.append(archive)
        Diagnostics(self.local)
        self.assertEqual(list(self.logs.glob('*.gz')), archives[-1:])
        self.assertEqual(archives[-1].stat().st_mode & 0o777, 0o600)
        os.utime(archives[-1], (modified - 14 * 86400,) * 2)
        Diagnostics(self.local)
        self.assertFalse(archives[-1].exists())

    def cli(self, *args):
        output = StringIO()
        with patch('sys.argv', ['telegram-codex', '--root', str(self.root), 'logs', *args]), redirect_stdout(output):
            main()
        return output.getvalue().splitlines()

    def test_cli_tails_last_hundred_and_filters_across_archives_without_login(self):
        diagnostics = Diagnostics(self.local, debug=True)
        for _ in range(102):
            diagnostics.record('recover', {'status':'finished'})
        with patch('time.time', return_value=time.time() - 7200):
            diagnostics.record('recover', {'status':'blocked'})
        yesterday = time.time() - 86400
        os.utime(self.logs / 'listener.log', (yesterday, yesterday))
        diagnostics.record('dispatch_pending', {'status':'idle'})
        self.assertEqual(len(self.cli()), 100)
        self.assertEqual(len(self.cli('--level', 'warning')), 1)
        self.assertEqual(self.cli('--level', 'WARNING', '--since', '1h'), [])
        self.assertEqual(len(self.cli('--level', 'INFO', '--lines', '200')), 102)
        self.assertIn('DEBUG dispatch_pending idle', self.cli('--since','10m','--lines','1')[0])

    def test_follow_keeps_filter_across_rotation(self):
        diagnostics = Diagnostics(self.local)
        diagnostics.record('recover', {'status':'blocked'})
        with subprocess.Popen([sys.executable, '-m', 'telegram_integration.cli', '--root',
                               str(self.root), 'logs', '--level', 'warning', '--follow'],
                              stdout=subprocess.PIPE) as process:
            try:
                self.assertTrue(select.select([process.stdout], [], [], 4)[0])
                self.assertIn(b'recover blocked', process.stdout.readline())
                yesterday = time.time() - 86400
                os.utime(self.logs / 'listener.log', (yesterday, yesterday))
                diagnostics.record('recover', {'status':'finished'})
                diagnostics.record('dispatch_pending', {'status':'blocked'})
                self.assertTrue(select.select([process.stdout], [], [], 4)[0])
                self.assertIn(b'dispatch_pending blocked', process.stdout.readline())
            finally:
                process.terminate()

    def test_log_write_failure_cannot_stop_dispatch_or_leak_data(self):
        diagnostics = Diagnostics(self.local)
        destination = self.local / 'unrelated'
        destination.write_text('unchanged')
        (self.logs / 'listener.log').symlink_to(destination)
        with redirect_stderr(StringIO()) as errors:
            diagnostics.record('dispatch_pending', {'status':'finished', 'reason':'private'})
        self.assertEqual(destination.read_text(), 'unchanged')
        self.assertNotIn('private', errors.getvalue())

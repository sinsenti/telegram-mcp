import unittest
import test_monitoring
from test_telegram import Client, TelethonAdapter, functions
from telegram_integration.application import Application
from telegram_integration.contracts import Message


class ProgressTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUpBase = test_monitoring.MonitoringTests.asyncSetUp
    asyncTearDown = test_monitoring.MonitoringTests.asyncTearDown
    event = test_monitoring.MonitoringTests.event
    latest = test_monitoring.MonitoringTests.latest
    self_id = test_monitoring.MonitoringTests.self_id

    async def asyncSetUp(self):
        await self.asyncSetUpBase()
        self.sent, self.edits, self.results = [], [], []

        async def send(group, source, text, topic, *, random_id):
            self.sent.append((group, source, topic, text, random_id))
            return str(500 + len(self.sent))

        async def edit(group, message, text):
            self.edits.append((group, message, text))

        async def trigger(group, message):
            return Message(group, message, '#codex greeting', topic_id=2)

        async def result(*args):
            self.results.append(args)
            return str(600 + len(self.results))

        self.telegram.send_progress = send
        self.telegram.edit_progress = edit
        self.telegram.message = trigger
        await self.app.handle({'action': 'monitor_enable'})
        self.telegram.send_text = self.telegram.send_document = result

    async def test_cli_opt_out_keeps_stage_only_progress_and_final_files(self):
        import asyncio
        import io
        import json
        import os
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from telegram_integration import cli
        from telegram_integration.contracts import RunResult

        async def run(*args, on_turn_accepted, on_commentary=None, **kwargs):
            await on_turn_accepted('owned')
            if on_commentary:
                await on_commentary('owned', 'Private project details')
                # Give the receipt worker an opportunity to publish before completion.
                await asyncio.sleep(0.05)
            return RunResult('Done', 'Hello', 'owned')

        self.codex.run = run
        await self.event(topic_id=2)
        await self.app.close()
        local = self.root / '.local'
        local.mkdir()
        (self.root / 'db').rename(local / 'state.sqlite')
        output = io.StringIO()
        client = AsyncMock()
        client.is_user_authorized.return_value = True
        with (patch.dict(os.environ, dict(TELEGRAM_API_ID='1', TELEGRAM_API_HASH='fixture',
                                         TELEGRAM_LIVE_PREVIEW='0'), clear=True),
              patch.object(cli, 'TelegramClient', return_value=client),
              patch.object(cli, 'TelethonAdapter', return_value=self.telegram),
              patch.object(cli, 'CodexAppServer', return_value=self.codex),
              patch.object(cli, 'CodexProjectCatalog', return_value=self.catalog),
              redirect_stdout(output)):
            await cli.run(SimpleNamespace(root=self.root, mode='command', command='{"action":"dispatch_pending"}'))
        self.assertEqual(json.loads(output.getvalue())['status'], 'finished')
        self.assertFalse(any('\n' in text for _, _, text in self.edits))
        self.assertTrue(any('Running' in text for _, _, text in self.edits))
        self.assertEqual((len(self.sent), len(self.results)), (1, 2))

    async def restart(self, *, live_preview=True):
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog, live_preview=live_preview)
        await self.app.handle({'action': 'monitor_enable'})

    async def test_second_client_cannot_replace_live_turn_preview(self):
        import asyncio
        from telegram_integration.contracts import RunResult
        preview, finish = asyncio.Event(), asyncio.Event()

        async def run(*args, on_turn_accepted, on_commentary, **kwargs):
            await on_turn_accepted('owned')
            await on_commentary('owned', 'Reading the examples.')
            preview.set()
            await finish.wait()
            return RunResult('Done', 'Hello', 'owned')

        self.codex.run = run
        await self.event(topic_id=2)
        other = Application(self.root/'db', self.root/'tasks', self.telegram,
                            self.codex, catalog=self.catalog)
        self.addAsyncCleanup(other.close)
        owner = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        try:
            await asyncio.wait_for(preview.wait(), 2)
            await other.handle({'action': 'dispatch_pending'})
            self.assertTrue(self.edits[-1][2].endswith('Reading the examples.'), self.edits)
        finally:
            finish.set()
            await owner
        self.assertIn('Finished', self.edits[-1][2])

    async def test_latest_commentary_edits_one_receipt_and_stays_out_of_followup(self):
        from pathlib import Path
        from telegram_integration.contracts import Context, RunResult
        await self.restart(live_preview=True)
        callbacks = []
        prompts = []

        async def run(chat, cwd, prompt, *, on_turn_accepted, on_commentary, **kwargs):
            prompts.append(prompt)
            turn = f'turn-{len(prompts)}'
            await on_turn_accepted(turn)
            if not callbacks:
                await on_commentary('other', 'Wrong turn')
                await on_commentary(turn, 'Reading the examples.')
                await on_commentary(turn, 'Checking the totals.')
                await self.app.handle({'action': 'monitor_refresh'})
            else:
                await callbacks[0]('turn-1', 'Late update')
            callbacks.append(on_commentary)
            return RunResult('Done', 'Hello', turn)

        self.codex.run = run
        await self.event(topic_id=2)
        result = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(result['status'], 'finished', result)
        previews = [text for _, _, text in self.edits if '\n' in text]
        self.assertEqual([text.split('\n', 1)[1] for text in previews],
                         ['Checking the totals.'])
        self.assertEqual({mid for _, mid, _ in self.edits}, {501})
        self.assertEqual((len(self.sent), len(self.results)), (1, 2))
        terminal = self.edits[-1]
        await callbacks[0]('turn-1', 'Late update')
        self.assertEqual(self.edits[-1], terminal)
        self.assertIn('Finished', terminal[2])

        async def history(group, message, scope, *, upper_bound=None):
            return Context((Message(10, 501, previews[-1], topic_id=2, reply_to_id=101),
                            Message(10, 701, '#codex revise', topic_id=2)))

        await self.restart(live_preview=True)
        self.telegram.context = history
        await self.event(701, topic_id=2)
        result = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(result['status'], 'finished', result)
        self.assertNotIn('Checking the totals.', (Path(result['folder']) / 'input-2.txt').read_text())
        self.assertNotIn('Checking the totals.', prompts[-1])
        self.assertNotIn(previews[-1], prompts[-1])
        self.assertNotIn('Late update', str(self.edits))

    async def test_default_preserves_free_form_technical_commentary(self):
        from telegram_integration.contracts import RunResult
        update = ('  Проверяю **авторизацию** в `src/认证.py` — ошибка `TokenError` 🔎\n'
                  '```python\n    config = {"password": None}\n```\n'
                  'المسار: /tmp/example.txt — #codex\n')

        async def run(*args, on_turn_accepted, on_commentary, **kwargs):
            await on_turn_accepted('owned')
            await on_commentary('owned', update)
            await self.app.handle({'action': 'monitor_refresh'})
            return RunResult('Done', 'Hello', 'owned')

        self.codex.run = run
        await self.event(topic_id=2)
        result = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(result['status'], 'finished', result)
        self.assertEqual([(group, mid, text.partition('\n')[2]) for group, mid, text in self.edits
                          if '\n' in text], [(10, 501, update)])
        self.assertIn('Finished', self.edits[-1][2])
        self.assertEqual((len(self.sent), len(self.results)), (1, 2))

    async def test_long_unicode_preview_fits_one_edit_without_repeated_truncation(self):
        from unittest.mock import patch
        from telegram_integration.contracts import RunResult
        now = [1000]

        async def run(*args, on_turn_accepted, on_commentary, **kwargs):
            await on_turn_accepted('owned')
            await on_commentary('owned', '🔎' * 3000)
            await self.app.handle({'action': 'monitor_refresh'})
            now[0] += 6
            await self.app.handle({'action': 'monitor_refresh'})
            now[0] += 54
            await self.app.handle({'action': 'monitor_refresh'})
            return RunResult('Done', 'Hello', 'owned')

        self.codex.run = run
        with patch('time.time', lambda: now[0]):
            await self.event(topic_id=2)
            result = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(result['status'], 'finished', result)
        previews = [text for _, _, text in self.edits if '\n' in text]
        self.assertEqual(len(previews), 2)
        for text in previews:
            self.assertLessEqual(len(text.encode('utf-16-le')), 8000)
            self.assertRegex(text, r'^Running · [^\n]+\n🔎{1900,}…$')
        self.assertIn('Finished', self.edits[-1][2])
        self.assertEqual((len(self.sent), len(self.results)), (1, 2))

    async def test_reconnect_edits_only_latest_complete_update_on_existing_receipt(self):
        from telegram_integration.contracts import RunResult
        await self.restart(live_preview=True)
        edit = self.telegram.edit_progress

        async def offline(*args):
            raise ConnectionError()

        async def run(*args, on_turn_accepted, on_commentary, **kwargs):
            await on_turn_accepted('owned')
            self.telegram.edit_progress = offline
            await on_commentary('owned', 'Reading the examples.')
            await self.app.handle({'action': 'monitor_refresh'})
            await on_commentary('owned', 'Checking the totals.')
            self.telegram.edit_progress = edit
            await self.app.handle({'action': 'monitor_enable'})
            return RunResult('Done', 'Hello', 'owned')

        self.codex.run = run
        await self.event(topic_id=2)
        await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual([(mid, text.split('\n')[1]) for _, mid, text in self.edits if '\n' in text],
                         [(501, 'Checking the totals.')])
        self.assertEqual((len(self.sent), len(self.results)), (1, 2))
        self.assertIn('Finished', self.edits[-1][2])

    async def test_commentary_shows_current_elapsed_time_and_survives_minute_tick(self):
        await self.restart(live_preview=True)
        from unittest.mock import patch
        from telegram_integration.contracts import RunResult
        now = [1000]

        async def run(*args, on_turn_accepted, on_commentary, **kwargs):
            await on_turn_accepted('owned')
            now[0] += 17
            await on_commentary('owned', 'Checking the totals.')
            await self.app.handle({'action': 'monitor_refresh'})
            now[0] += 60
            await self.app.handle({'action': 'monitor_refresh'})
            return RunResult('Done', 'Hello', 'owned')

        self.codex.run = run
        with patch('time.time', lambda: now[0]):
            await self.event(topic_id=2)
            await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual([text for _, _, text in self.edits if '\n' in text],
                         ['Running · 17s\nChecking the totals.', 'Running · 1m 17s\nChecking the totals.'])

    async def test_burst_flushes_latest_after_five_seconds_without_polling(self):
        import asyncio
        from unittest.mock import patch
        from telegram_integration.contracts import RunResult
        await self.restart(live_preview=True)
        loop = asyncio.get_running_loop()
        clock = loop.time
        elapsed = [0]
        previews = asyncio.Queue()
        edit = self.telegram.edit_progress

        async def observe(group, message, text):
            await edit(group, message, text)
            if '\n' in text:
                previews.put_nowait(text)

        async def run(*args, on_turn_accepted, on_commentary, **kwargs):
            await on_turn_accepted('owned')
            await on_commentary('owned', 'Reading the inputs.')
            await asyncio.wait_for(previews.get(), 1)
            for second, text in [(1, 'Making changes.'), (4, 'Running tests.')]:
                elapsed[0] = second
                await on_commentary('owned', text)
                await self.app.handle({'action': 'monitor_refresh'})
            elapsed[0] = 5
            await asyncio.wait_for(previews.get(), 1)
            return RunResult('Done', 'Hello', 'owned')

        self.telegram.edit_progress = observe
        self.codex.run = run
        with (patch.object(loop, 'time', lambda: clock() + elapsed[0]),
              patch('time.time', lambda: 1000 + elapsed[0]),
              patch.object(loop, 'slow_callback_duration', 10)):
            await self.event(topic_id=2)
            result = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(result['status'], 'finished', result)
        self.assertEqual([text for _, _, text in self.edits if '\n' in text],
                         ['Running · 0s\nReading the inputs.', 'Running · 5s\nRunning tests.'])
        self.assertIn('Finished', self.edits[-1][2])

    async def test_admission_survives_duplicate_and_restart_and_positions_advance(self):
        await self.event(topic_id=2)
        await self.event(topic_id=2)
        await self.event(102, topic_id=2)
        self.assertEqual([msg[:3] for msg in self.sent], [(10, 101, 2), (10, 102, 2)])
        self.assertIn('Queue position 2', self.sent[1][3])
        await self.restart()
        await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(any(mid == 501 and 'Finished' in text for _, mid, text in self.edits))
        self.assertTrue(any(mid == 502 and 'Queue position 1' in text for _, mid, text in self.edits))
        self.assertEqual([(g, src, topic) for g, src, _, topic in self.results], [(10, 101, 2)] * 2)

    async def test_verified_turn_and_minute_refresh_freeze_at_terminal_time(self):
        from unittest.mock import patch
        from telegram_integration.contracts import RunResult
        now = [1000]

        async def run(*args, on_turn_accepted, **kwargs):
            await on_turn_accepted('turn')
            now[0] += 59
            await self.app.handle({'action': 'monitor_refresh'})
            now[0] += 1
            await self.app.handle({'action': 'monitor_refresh'})
            now[0] += 7
            return RunResult('Done', 'Hello', 'turn')

        self.codex.run = run
        with patch('time.time', lambda: now[0]):
            await self.event(topic_id=2)
            await self.app.handle({'action': 'dispatch_pending'})
            now[0] += 600
            await self.restart()
        updates = [text for _, _, text in self.edits]
        self.assertIn('Preparing · 0s', updates)
        self.assertEqual([x for x in updates if 'Running' in x], ['Running · 0s', 'Running · 1m 00s'])
        self.assertIn('Delivering · 1m 07s', updates)
        self.assertEqual(updates[-1], 'Finished · 1m 07s')

    async def test_deleted_receipt_retires_without_replacement_and_result_survives(self):
        from telegram_integration.contracts import MissingMessage
        async def edit(group, message, text):
            self.edits.append(message)
            raise MissingMessage("deleted")
        self.telegram.edit_progress = edit
        await self.event(topic_id=2)
        await self.app.handle({'action': 'dispatch_pending'})
        await self.restart()
        self.assertEqual(self.edits, [501])
        self.assertEqual((len(self.sent), len(self.results), len(self.codex.runs)), (1, 2, 1))

    async def test_lost_receipt_ack_does_not_block_results_or_leak_into_followup(self):
        from telegram_integration.contracts import Context
        from pathlib import Path
        send = self.telegram.send_progress

        async def lost(*args, **kwargs):
            await send(*args, **kwargs)
            raise TimeoutError()

        self.telegram.send_progress = lost
        await self.event(topic_id=2)
        await self.restart()
        await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual((len(self.sent), len(self.results), len(self.codex.runs)), (1, 2, 1))

        async def history(group, message, scope, *, upper_bound=None):
            return Context((Message(10, 501, self.sent[0][3], topic_id=2, reply_to_id=101),
                            Message(10, 701, '#codex revise', topic_id=2)))

        self.telegram.context = history
        self.telegram.send_progress = send
        await self.event(701, topic_id=2)
        result = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(result['status'], 'finished', result)
        self.assertNotIn('Queue position', (Path(result['folder']) / 'input-2.txt').read_text())
        await self.app.handle(dict(action='telegram_send_ack', random_id=self.sent[0][-1], message_id=501))
        self.assertTrue(any(mid == 501 and 'Finished' in text for _, mid, text in self.edits))

    async def test_interrupted_delivery_alerts_separately_and_recovery_finishes_same_receipt(self):
        failed = True

        async def upload(*args, random_id):
            if failed:
                raise TimeoutError('/private/path')
            self.results.append(args)
            return '650'

        self.telegram.send_document = upload
        await self.event(topic_id=2)
        result = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(len(self.results), 2)
        self.assertIn('delivery', self.results[1][2])
        self.assertNotIn('/private', self.results[1][2])
        self.assertIn('Delivery incomplete', self.edits[-1][2])
        failed = False
        await self.restart()
        await self.app.handle({'action': 'reconcile_reports', 'task_id': result['task_id']})
        self.assertEqual((len(self.sent), len(self.results), len(self.codex.runs)), (1, 3, 1))
        self.assertIn('Finished', self.edits[-1][2])

    async def test_flood_wait_survives_stages_reconnect_and_restart_but_not_block_results(self):
        from telethon.errors import FloodWaitError
        from unittest.mock import patch
        from telegram_integration.contracts import RunResult
        await self.restart(live_preview=True)
        edit = self.telegram.edit_progress
        now = [1000]
        attempts = []

        async def limited(group, message, text):
            attempts.append((now[0], message, text))
            if '\n' in text:
                raise FloodWaitError(request=None, capture=95)
            await edit(group, message, text)

        async def run(*args, on_turn_accepted, on_commentary, **kwargs):
            await on_turn_accepted('owned')
            await on_commentary('owned', 'Checking the totals.')
            await self.app.handle({'action': 'monitor_refresh'})
            now[0] += 2
            await self.app.handle({'action': 'monitor_enable'})
            return RunResult('Done', 'Hello', 'owned')

        self.telegram.edit_progress = limited
        self.codex.run = run
        with patch('time.time', lambda: now[0]):
            await self.event(topic_id=2)
            await self.app.handle({'action': 'dispatch_pending'})
            self.assertEqual(len(self.results), 2)
            now[0] += 92
            await self.restart()
            self.assertEqual(attempts[-1], (1000, 501, 'Running · 0s\nChecking the totals.'))
            now[0] += 1
            await self.app.handle({'action': 'monitor_refresh'})
        self.assertEqual(attempts[-1], (1095, 501, 'Finished · 2s'))
        self.assertEqual((len(self.sent), len(self.results)), (1, 2))

    async def test_transient_terminal_edit_retries_on_restart_without_polling_storm(self):
        edit = self.telegram.edit_progress

        async def offline(group, message, text):
            await edit(group, message, text)
            if 'Finished' in text:
                raise TimeoutError()

        self.telegram.edit_progress = offline
        await self.event(topic_id=2)
        await self.app.handle({'action': 'dispatch_pending'})
        for _ in range(3):
            await self.app.handle({'action': 'dispatch_pending'})
        terminal = self.edits[-1]
        self.assertIn('Finished', terminal[2])
        self.assertEqual(self.edits.count(terminal), 1)
        self.telegram.edit_progress = edit
        await self.restart()
        self.assertEqual(self.edits.count(terminal), 2)
        self.assertEqual(len(self.sent), 1)

    async def test_revocation_disallows_stale_terminal_edit_after_readmission(self):
        edit = self.telegram.edit_progress
        groups = {10}

        async def offline(group, message, text):
            raise TimeoutError()

        async def allowed(folder):
            return groups

        self.telegram.allowed_groups = allowed
        self.telegram.edit_progress = offline
        await self.event(topic_id=2)
        await self.app.handle({'action': 'dispatch_pending'})
        groups.clear()
        await self.app.handle({'action': 'folder_changed'})
        self.telegram.edit_progress = edit
        groups.add(10)
        await self.restart()
        self.assertEqual(self.edits, [])

    async def test_inflight_preview_finishes_before_cleanup_but_not_before_results(self):
        import asyncio
        from telegram_integration.contracts import RunResult
        await self.restart(live_preview=True)
        started = asyncio.Event()
        delivered = asyncio.Event()
        release = asyncio.Event()
        edit = self.telegram.edit_progress
        send = self.telegram.send_document

        async def slow(group, message, text):
            if '\n' in text:
                started.set()
                await release.wait()
            await edit(group, message, text)

        async def document(*args):
            result = await send(*args)
            delivered.set()
            return result

        async def run(*args, on_turn_accepted, on_commentary, **kwargs):
            await on_turn_accepted('owned')
            await on_commentary('owned', 'Reading the inputs.')
            await started.wait()
            await on_commentary('owned', 'Making changes.')
            return RunResult('Done', 'Hello', 'owned')

        self.telegram.edit_progress = slow
        self.telegram.send_document = document
        self.codex.run = run
        await self.event(topic_id=2)
        task = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        try:
            await asyncio.wait_for(delivered.wait(), 2)
            await asyncio.sleep(0)
        finally:
            release.set()
            await task
        self.assertEqual(len(self.results), 2)
        self.assertEqual([text.split('\n')[1] for _, _, text in self.edits if '\n' in text],
                         ['Reading the inputs.'])
        self.assertIn('Finished', self.edits[-1][2])

    async def test_slow_progress_cannot_overwrite_completion_or_hold_up_delivery(self):
        import asyncio
        from unittest.mock import patch
        started = asyncio.Event()
        release = asyncio.Event()
        edit = self.telegram.edit_progress

        async def slow(group, message, text):
            if 'Queue position' in text:
                started.set()
                await release.wait()
            await edit(group, message, text)

        self.telegram.edit_progress = slow
        with patch('time.time', return_value=1000):
            await self.event(topic_id=2)
        with patch('time.time', return_value=1060):
            refresh = asyncio.create_task(self.app.handle({'action': 'monitor_refresh'}))
            try:
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.wait_for(self.app.handle({'action': 'dispatch_pending'}), 1)
                self.assertEqual(len(self.results), 2)
            finally:
                release.set()
                await refresh
        self.assertIn('Finished', self.edits[-1][2])

    async def test_delayed_queue_edit_from_another_client_cannot_replace_completion(self):
        import asyncio
        from unittest.mock import patch
        started, release = asyncio.Event(), asyncio.Event()
        edit = self.telegram.edit_progress

        async def slow(group, message, text):
            if 'Queue position' in text:
                started.set()
                await release.wait()
            await edit(group, message, text)

        self.telegram.edit_progress = slow
        other = Application(self.root/'db', self.root/'tasks', self.telegram,
                            self.codex, catalog=self.catalog)
        self.addAsyncCleanup(other.close)
        with patch('time.time', return_value=1000):
            await self.event(topic_id=2)
        with patch('time.time', return_value=1060):
            refresh = asyncio.create_task(other.handle({'action': 'monitor_refresh'}))
            try:
                await asyncio.wait_for(started.wait(), 2)
                result = await asyncio.wait_for(self.app.handle({'action': 'dispatch_pending'}), 2)
                self.assertEqual(result['status'], 'finished', result)
            finally:
                release.set()
                await refresh
        self.assertIn('Finished', self.edits[-1][2])

    async def test_delayed_first_receipt_catches_up_to_another_clients_completion(self):
        import asyncio
        started, release = asyncio.Event(), asyncio.Event()
        send = self.telegram.send_progress

        async def slow(*args, random_id):
            started.set()
            await release.wait()
            return await send(*args, random_id=random_id)

        self.telegram.send_progress = slow
        other = Application(self.root/'db', self.root/'tasks', self.telegram,
                            self.codex, catalog=self.catalog)
        self.addAsyncCleanup(other.close)
        admission = asyncio.create_task(self.event(topic_id=2))
        try:
            await asyncio.wait_for(started.wait(), 2)
            result = await asyncio.wait_for(other.handle({'action': 'dispatch_pending'}), 2)
            self.assertEqual(result['status'], 'finished', result)
        finally:
            release.set()
            await admission
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.edits and 'Finished' in self.edits[-1][2], self.edits)

    async def test_busy_chat_does_not_repeat_stage_edits_on_each_check(self):
        await self.event(topic_id=2)
        await self.app.handle({'action': 'dispatch_pending'})
        observe = self.codex.observe_chat

        async def active(chat, cwd):
            return dict(await observe(chat, cwd), status={'type': 'active', 'activeFlags': []})

        self.codex.observe_chat = active
        await self.event(102, topic_id=2)
        await self.app.handle({'action': 'dispatch_pending'})
        self.assertIn('Waiting for chat', self.edits[-1][2])
        count = len(self.edits)
        await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(len(self.edits), count)

    async def test_unconfirmed_execution_has_separate_safe_attention_reply(self):
        async def run(*args, on_turn_accepted, **kwargs):
            await on_turn_accepted('turn')
            raise ConnectionError('/private/state')

        self.codex.run = run
        await self.event(topic_id=2)
        await self.app.handle({'action': 'dispatch_pending'})
        self.assertIn('Outcome uncertain', self.edits[-1][2])
        self.assertEqual(len(self.results), 1)
        self.assertIn('#status', self.results[0][2])
        self.assertNotIn('/private', self.results[0][2])

    async def test_cancel_during_lost_connection_waits_for_terminal_observation(self):
        import test_cancel
        from telegram_integration.contracts import TurnObservation
        self.sources = {}
        self.messages = {}

        async def message(group, identity):
            return self.sources[identity]

        async def run(*args, on_turn_accepted, **kwargs):
            await on_turn_accepted('owned')
            await self.app.handle(test_cancel.CancellationTests.event(self, 102, '#cancel'))
            raise ConnectionError()

        async def interrupt(*args):
            raise ConnectionError()

        async def observe(*args):
            return TurnObservation('owned', 'interrupted')

        self.telegram.message = message
        self.codex.run = run
        self.codex.interrupt_turn = interrupt
        self.codex.observe_turn = observe
        await self.app.handle(test_cancel.CancellationTests.event(self, 101, '#codex task'))
        await self.app.handle({'action': 'dispatch_pending'})
        self.assertIn('Interruption uncertain', self.edits[-1][2])
        await self.restart()
        await self.app.handle({'action': 'recover'})
        self.assertIn('Cancelled', self.edits[-1][2])
        self.assertEqual(len(self.sent), 1)

    async def test_cancelled_retry_reuses_one_receipt_across_restart(self):
        import test_cancel
        from telegram_integration.contracts import RunResult, TurnInterrupted
        self.sources, self.messages = {}, {}
        event = test_cancel.CancellationTests.event
        attempts = []

        async def message(group, identity):
            return self.sources[identity]

        async def run(*args, on_turn_accepted, **kwargs):
            turn = f'owned-{len(attempts) + 1}'
            attempts.append(turn)
            await on_turn_accepted(turn)
            if turn == 'owned-1':
                return RunResult('Blocked', 'Prior work', turn, status='blocked')
            await self.app.handle(event(self, 103, '#cancel', reply=101))
            raise TurnInterrupted(turn)

        async def interrupt(chat, cwd, turn):
            self.assertEqual(turn, 'owned-2')

        self.telegram.message = message
        self.codex.run = run
        self.codex.interrupt_turn = interrupt
        await self.app.handle(event(self, 101, '#codex task', topic_id=2))
        await self.app.handle({'action': 'dispatch_pending'})
        self.assertIn('Blocked', self.edits[-1][2])
        await self.app.handle(event(self, 102, '#retry', reply=101))
        await self.restart()
        await self.app.handle({'action': 'dispatch_pending'})
        await self.restart()
        await self.app.handle({'action': 'recover'})
        self.assertEqual(attempts, ['owned-1', 'owned-2'])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual({mid for _, mid, _ in self.edits}, {501})
        stages = [text.split(' · ')[0] for _, _, text in self.edits]
        self.assertEqual(stages[-3:], ['Running', 'Interruption requested', 'Cancelled'])

    async def test_long_turn_ticks_without_waiting_for_other_commands(self):
        import asyncio
        from unittest.mock import patch
        from telegram_integration.contracts import RunResult
        loop = asyncio.get_running_loop()
        start = loop.time()
        clock = [start]

        async def run(*args, on_turn_accepted, **kwargs):
            await on_turn_accepted('owned')
            await asyncio.sleep(0)
            clock[0] += 60
            for _ in range(5):
                await asyncio.sleep(0)
            return RunResult('Done', 'Hello', 'owned')

        self.codex.run = run
        with (patch.object(loop, 'time', lambda: clock[0]),
              patch.object(loop, 'slow_callback_duration', 61),
              patch('time.time', lambda: clock[0])):
            await self.event(topic_id=2)
            await self.app.handle({'action': 'dispatch_pending'})
        self.assertIn('Running · 1m 00s', [text for _, _, text in self.edits])


    async def test_initial_flood_rejection_retries_same_identity_only_after_deadline(self):
        from telethon.errors import FloodWaitError
        from unittest.mock import patch
        now = [1000]
        attempts = []
        send = self.telegram.send_progress

        async def limited(group, source, text, topic, *, random_id, before_rpc):
            before_rpc()
            attempts.append((now[0], random_id))
            if len(attempts) == 1:
                raise FloodWaitError(request=None, capture=15)
            return await send(group, source, text, topic, random_id=random_id)

        self.telegram.send_progress = limited
        with patch('time.time', lambda: now[0]):
            await self.event(topic_id=2)
            now[0] += 14
            await self.restart()
            self.assertEqual(len(attempts), 1)
            now[0] += 1
            await self.app.handle({'action': 'monitor_refresh'})
            await self.app.handle({'action': 'dispatch_pending'})
        identity = attempts[0][1]
        self.assertEqual(attempts, [(1000, identity), (1015, identity)])
        self.assertEqual((len(self.sent), len(self.results)), (1, 2))
        self.assertIn('Finished', self.edits[-1][2])

    async def test_pre_rpc_failure_restores_receipt_with_original_identity(self):
        ids = []
        send = self.telegram.send_progress

        async def offline(group, source, text, topic, *, random_id, before_rpc=None):
            ids.append(random_id)
            if len(ids) == 1:
                raise ConnectionError("peer lookup failed")
            before_rpc()
            return await send(group, source, text, topic, random_id=random_id)

        self.telegram.send_progress = offline
        await self.event(topic_id=2)
        await self.restart()
        self.assertEqual(ids, [ids[0]] * 2)
        self.assertEqual(len(self.sent), 1)


class ProgressAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_progress_exposes_even_short_flood_waits_without_changing_normal_sends(self):
        from unittest.mock import patch
        from telegram_integration.progress_client import TelegramClient
        from telethon.errors import FloodWaitError, SlowModeWaitError
        from telethon.network import MTProtoSender
        from telethon.sessions import MemorySession

        fixture = Client()
        client = TelegramClient(MemorySession(), 1, 'offline', flood_sleep_threshold=60)
        client.get_entity = fixture.get_entity
        client.get_input_entity = fixture.get_input_entity
        adapter = TelethonAdapter(client)
        rejected = set()

        async def network(request, *, ordered):
            if isinstance(request, (functions.messages.SendMessageRequest, functions.messages.EditMessageRequest)):
                if request.message not in rejected:
                    rejected.add(request.message)
                    # Slow mode isn't cached across sends; the normal reply must
                    # encounter its own wait and use Telethon's built-in retry.
                    error = FloodWaitError if request.message == 'Running' else SlowModeWaitError
                    raise error(request=request, capture=15)
            return await fixture(request)

        with (patch.object(MTProtoSender, 'send', side_effect=network),
              patch('asyncio.sleep') as sleep):
            group, = await adapter.allowed_groups(7)
            with self.assertRaises(SlowModeWaitError):
                await adapter.send_progress(group, 101, 'Accepted', 2, random_id=99)
            with self.assertRaises(FloodWaitError):
                await adapter.edit_progress(group, 500, 'Running')
            sleep.assert_not_awaited()
            self.assertEqual(await adapter.send_text(group, 101, 'Done', 2), '500')
            sleep.assert_awaited_once_with(15)

    async def test_only_admission_uses_silent_send_and_updates_are_raw_edits(self):
        client = Client()
        adapter = TelethonAdapter(client)
        group, = await adapter.allowed_groups(7)
        identity = await adapter.send_progress(group, 101, 'Accepted', 2, random_id=99)
        sent = client.requests[-1]
        self.assertEqual((sent.silent, sent.reply_to.reply_to_msg_id, sent.reply_to.top_msg_id,
                          sent.random_id), (True, 101, 2, 99))
        await adapter.edit_progress(group, int(identity), 'Running')
        edit = client.requests[-1]
        self.assertIsInstance(edit, functions.messages.EditMessageRequest)
        self.assertEqual((edit.id, edit.message), (500, 'Running'))
        await adapter.send_text(group, 101, 'Done', 2)
        self.assertFalse(client.requests[-1].silent)

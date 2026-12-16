"""Owner retries via Telegram and the normal execution worker."""
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import test_commands
from telegram_integration.application import Application
from telegram_integration.contracts import Attachment, Context, InputEvidence, Message, RunResult, TurnObservation


class RetryTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = test_commands.CommandTests.asyncTearDown
    self_id = test_commands.CommandTests.self_id
    latest = test_commands.CommandTests.latest
    event = test_commands.CommandTests.event

    async def asyncSetUp(self):
        await test_commands.CommandTests.asyncSetUp(self)
        self.replies = {}
        self.starts = []
        self.block_first = True

        async def message(group, identity):
            return Message(group, identity, self.messages[identity], topic_id=2,
                           reply_to_id=self.replies.get(identity))

        async def context(group, identity, scope, **kwargs):
            return Context((Message(group, identity, self.messages[identity], True, 2,
                                    attachment=Attachment('sample', 'note.txt')),))

        async def download(group, identity, attachment, stream):
            stream.write(b'original')

        async def run(chat, cwd, prompt, *, inputs, client_request_id, on_turn_accepted, **kwargs):
            self.starts.append((chat, cwd, prompt, inputs, client_request_id))
            turn = f'turn-{len(self.starts)}'
            await on_turn_accepted(turn)
            if self.block_first and len(self.starts) == 1:
                return RunResult('Blocked', 'Prior work', turn, status='blocked')
            return self.success(turn)

        self.telegram.message = message
        self.telegram.context = context
        self.telegram.download = download
        self.codex.run = run
        await self.app.handle(self.event(101, '#codex Read the attachment'))

    def success(self, turn):
        evidence = InputEvidence('10:101:sample', 'interpreted', 'original')
        return RunResult('Read', 'Done', turn, (evidence,))

    async def restart(self):
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog)

    async def command(self, identity=102, text='#retry', reply=101, age=0):
        self.replies[identity] = reply
        sent = datetime.now(timezone.utc) - timedelta(seconds=age)
        return await self.app.handle(self.event(identity, text, created_at=sent.isoformat()))

    async def dispatch(self):
        return await self.app.handle({'action': 'dispatch_pending'})

    async def test_retry_uses_fixed_snapshot_and_new_run_once_across_restart(self):
        first = await self.dispatch()
        self.assertEqual(first['phase'], 'terminal_result', first)
        folder = Path(first['folder'])
        original = (folder/'run-result-1.json').read_bytes()
        self.messages[101] = '#codex Changed later'
        await self.command()
        await self.restart()
        await self.command()
        second = await self.dispatch()
        self.assertEqual(second['status'], 'finished', second)
        self.assertEqual(second['run'], 2)
        for key in ('task_id', 'chat_id', 'folder', 'message_id', 'topic_id'):
            self.assertEqual(first[key], second[key])
        self.assertEqual(self.starts[0][:4], self.starts[1][:4])
        self.assertNotEqual(self.starts[0][4], self.starts[1][4])
        self.assertEqual((folder/'run-result-1.json').read_bytes(), original)
        self.assertEqual((folder/'input-2.txt').read_text(), '#codex Read the attachment')
        await self.command()
        self.assertEqual((await self.dispatch())['status'], 'idle')
        self.assertEqual(len(self.starts), 2)

    async def test_missing_or_changed_inputs_block_retry_without_substitution(self):
        first = await self.dispatch()
        for identity, path in enumerate((Path(first['folder'])/'input-1.txt',
                                         Path(first['inputs'][0]['path'])), 102):
            saved = path.read_bytes()
            await self.command(identity)
            if identity == 102:
                path.unlink()
            else:
                path.write_bytes(b'changed')
            await self.dispatch()
            self.assertIn('input', self.sent[-1][2].lower())
            self.assertNotIn(str(path), self.sent[-1][2])
            self.assertEqual(len(self.starts), 1)
            path.write_bytes(saved)
            self.assertEqual((await self.dispatch())['status'], 'idle')

    async def test_changed_chat_placement_consumes_retry_without_running(self):
        await self.dispatch()
        await self.command()
        original = self.codex.observe_chat

        async def changed(chat, cwd):
            return dict(chat_id='different', cwd=str(cwd), project_id='server-help')

        self.codex.observe_chat = changed
        await self.dispatch()
        self.assertIn('chat', self.sent[-1][2].lower())
        self.codex.observe_chat = original
        self.assertEqual((await self.dispatch())['status'], 'idle')
        self.assertEqual(len(self.starts), 1)

    async def test_lost_delivery_ack_reuses_original_operation_and_confirmed_text(self):
        sends = []
        self.block_first = False

        async def send(group, message, document, topic, *, random_id):
            sends.append((group, message, document.content, topic, random_id))
            if len(sends) == 1:
                raise TimeoutError('Lost delivery acknowledgment')
            return '401'

        self.telegram.send_document = send
        first = await self.dispatch()
        self.assertEqual(first['phase'], 'reporting', first)
        await self.restart()
        await self.command()
        await self.dispatch()
        saved = await self.app.handle(dict(action='status', task_id=first['task_id']))
        self.assertEqual(saved['status'], 'finished')
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[0], sends[1])
        self.assertEqual(sends[0][:4], (10, 101, b'Done', 2))
        self.assertEqual(sum(text == 'Read' for _, _, text, _ in self.sent), 1)
        self.assertEqual(len(self.starts), 1)

    async def test_stale_command_and_wrong_direct_reply_cannot_repeat_work(self):
        await self.dispatch()
        await self.command(reply=100)
        self.assertEqual((await self.dispatch())['status'], 'idle')
        await self.command(103, age=301)
        self.assertIn('confirm', self.sent[-1][2].lower())
        self.assertEqual((await self.dispatch())['status'], 'idle')
        prompt = 200 + len(self.sent)
        await self.command(301, '1', prompt)
        self.assertEqual((await self.dispatch())['status'], 'finished')
        self.assertEqual(len(self.starts), 2)

    async def lost_start(self, status):
        async def lost(chat, cwd, prompt, *, client_request_id, **kwargs):
            self.starts.append((chat, cwd, client_request_id))
            raise TimeoutError('Lost start acknowledgment')

        async def find(chat, cwd, correlation):
            self.observed.append((chat, cwd, correlation))
            result = self.success('original') if status == 'completed' else None
            return TurnObservation('original', status, result)

        self.observed = []
        self.codex.find_turn = find
        run = self.codex.run
        self.codex.run = lost
        first = await self.dispatch()
        self.codex.run = run
        self.assertEqual(first['phase'], 'executing')
        await self.restart()
        await self.command()
        self.assertIn('duplicate', self.sent[-1][2].lower())
        self.assertEqual(len(self.starts), 1)
        await self.command(301, '1', 200 + len(self.sent))
        result = await self.dispatch()
        self.assertEqual(self.observed, [self.starts[0]])
        return result

    async def test_confirmation_reconciles_lost_start_before_repeating(self):
        result = await self.lost_start('completed')
        self.assertEqual(result['status'], 'finished', result)
        self.assertEqual((result['run'], result['turn_id']), (1, 'original'))
        self.assertEqual(len(self.starts), 1)

    async def test_confirmation_does_not_authorize_later_repeat_of_live_turn(self):
        result = await self.lost_start('inProgress')
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('running', self.sent[-1][2].lower())
        await self.dispatch()
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(len(self.observed), 1)

    async def test_confirmation_allows_one_new_run_after_unknown_outcome(self):
        result = await self.lost_start('unknown')
        self.assertEqual(result['status'], 'finished', result)
        self.assertEqual(result['run'], 2)
        await self.restart()
        await self.command(301, '1', 203)
        self.assertEqual((await self.dispatch())['status'], 'idle')
        self.assertEqual(len(self.starts), 2)

    async def test_known_failure_after_lost_ack_retries_in_original_chat(self):
        result = await self.lost_start('failed')
        self.assertEqual((result['status'], result['run']), ('finished', 2))
        self.assertEqual(self.starts[1][0], 'actual-chat')
        self.assertEqual(len(self.starts), 2)

    async def test_dispatch_does_not_redirect_queued_retry_to_another_run(self):
        first = await self.dispatch()
        await self.command()
        self.messages[103] = '#codex New task'

        async def blocked(chat, cwd, prompt, **kwargs):
            self.starts.append((chat, cwd, prompt))
            return RunResult('Blocked', 'Other work', 'other', status='blocked')

        self.codex.run = blocked
        newer = await self.app.handle(dict(action='followup', task_id=first['task_id'], message_id=103))
        self.assertEqual(newer['run'], 2, newer)
        await self.dispatch()
        saved = await self.app.handle(dict(action='status', task_id=first['task_id']))
        self.assertEqual((saved['run'], len(self.starts)), (2, 2))

    async def test_late_document_ack_finishes_without_resending_or_executing(self):
        self.block_first = False
        sends = []

        async def send(group, message, document, topic, *, random_id):
            sends.append(random_id)
            raise TimeoutError('Lost delivery acknowledgment')

        self.telegram.send_document = send
        first = await self.dispatch()
        self.assertEqual(first['phase'], 'reporting')
        await self.app.handle(dict(action='telegram_send_ack', random_id=sends[0], message_id=401))
        await self.command()
        result = await self.dispatch()
        self.assertEqual(result['status'], 'finished', result)
        self.assertEqual(result['report_ids'][-1], '401')
        self.assertEqual((len(self.starts), len(sends)), (1, 1))

    async def test_removed_marker_withdraws_retry_before_dispatch(self):
        await self.dispatch()
        await self.command()
        self.messages[101] = 'withdrawn'
        await self.dispatch()
        self.assertEqual(len(self.starts), 1)
        self.assertIn('withdrawn', self.sent[-1][2].lower())

    async def test_conflicting_retry_snapshot_does_not_replace_original_attempt(self):
        first = await self.dispatch()
        folder = Path(first['folder'])
        (folder/'input-2.txt').write_text('unrelated content')
        await self.command()
        await self.dispatch()
        saved = await self.app.handle(dict(action='status', task_id=first['task_id']))
        self.assertEqual((saved['run'], len(self.starts)), (1, 1))
        self.assertEqual((folder/'input-2.txt').read_text(), 'unrelated content')
        self.assertIn('input', self.sent[-1][2].lower())

    async def test_incomplete_capture_explains_why_current_history_cannot_be_used(self):
        async def missing(group, identity, attachment, stream):
            raise OSError('download failed')

        self.telegram.download = missing
        first = await self.dispatch()
        self.assertEqual(first['phase'], 'capturing_inputs')
        await self.command()
        await self.dispatch()
        self.assertIn('input', self.sent[-1][2].lower())
        self.assertEqual(self.starts, [])

    async def test_saved_retry_waits_for_both_original_accounts(self):
        from unittest.mock import AsyncMock
        self.codex.account_identity = AsyncMock(return_value='original-user')
        await self.dispatch()
        await self.command()
        await self.restart()
        self.telegram.self_id = AsyncMock(return_value=78)
        self.assertIn('login-qr', (await self.dispatch())['reason'])
        self.assertEqual(len(self.starts), 1)
        self.telegram.self_id = self.self_id
        self.codex.account_identity.return_value = 'changed-user'
        self.assertIn('codex login', (await self.dispatch())['reason'])
        self.assertEqual(len(self.starts), 1)
        self.codex.account_identity.return_value = 'original-user'
        self.assertEqual((await self.dispatch())['run'], 2)
        self.assertEqual(len(self.starts), 2)

    async def test_cancel_during_retry_interrupts_only_the_new_attempt(self):
        from telegram_integration.contracts import TurnInterrupted

        first = await self.dispatch()
        original = (Path(first['folder']) / 'run-result-1.json').read_bytes()
        calls = []

        async def interrupt(chat, cwd, turn):
            calls.append((chat, turn))

        async def run(chat, cwd, prompt, **kwargs):
            await kwargs['on_turn_accepted']('retry-turn')
            await self.command(103, '#cancel')
            await self.command(103, '#cancel')
            raise TurnInterrupted('retry-turn')

        self.codex.interrupt_turn = interrupt
        self.codex.run = run
        await self.command()
        result = await self.dispatch()
        self.assertEqual((result['run'], result['status']), (2, 'cancelled'))
        self.assertEqual(calls, [(first['chat_id'], 'retry-turn')])
        self.assertEqual((Path(first['folder']) / 'run-result-1.json').read_bytes(), original)
        await self.restart()
        await self.app.handle({'action': 'recover'})
        self.assertEqual((await self.dispatch())['status'], 'idle')
        self.assertEqual(sum('Interruption confirmed' in text for _, _, text, _ in self.sent), 1)

    async def test_delayed_actions_cannot_target_a_newer_retry(self):
        await self.dispatch()
        await self.command(104)
        self.success = lambda turn: RunResult('Blocked', 'Still blocked', turn, status='blocked')
        run = self.codex.run
        interruptions = []

        async def interrupt(*args):
            interruptions.append(args)

        async def delayed(*args, **kwargs):
            result = await run(*args, **kwargs)
            await self.command(102, '#cancel')
            return result

        self.codex.interrupt_turn = interrupt
        self.codex.run = delayed
        await self.dispatch()
        await self.restart()
        await self.command(103)
        await self.dispatch()
        self.assertEqual((len(interruptions), len(self.starts)), (0, 2))

    async def test_failed_retry_posts_one_separate_safe_notice_across_recovery(self):
        await self.dispatch()
        await self.command()
        self.success = lambda turn: RunResult('Blocked', '/private/secret', turn, status='blocked')
        before = len(self.sent)
        result = await self.dispatch()
        self.assertEqual(result['status'], 'blocked')
        await self.restart()
        await self.app.handle({'action': 'recover'})
        await self.dispatch()
        self.assertEqual(len(self.sent), before + 1)
        group, reply, text, topic = self.sent[-1]
        self.assertEqual((group, reply, topic), (10, 101, 2))
        self.assertIn('#status', text)
        self.assertNotIn('secret', text)

    async def test_cancel_predating_a_retry_cannot_withdraw_a_desktop_wait(self):
        from telegram_integration.contracts import ChatBusy

        async def busy(*args, **kwargs):
            raise ChatBusy('Desktop active')

        await self.dispatch()
        await self.command(104)
        run = self.codex.run
        self.codex.run = busy
        self.assertEqual((await self.dispatch())['status'], 'busy')
        await self.command(103, '#cancel')
        self.codex.run = run
        self.assertEqual((await self.dispatch())['status'], 'finished')
        self.assertEqual(len(self.starts), 2)

    async def test_codex_expiry_verifying_placement_preserves_queued_retry(self):
        from telegram_integration.authorization import CodexAuthorizationRequired

        await self.dispatch()
        await self.command()
        observe = self.codex.observe_chat

        async def expired(*args):
            raise CodexAuthorizationRequired()

        self.codex.observe_chat = expired
        paused = await self.dispatch()
        self.assertEqual(paused.get('service'), 'codex')
        self.codex.observe_chat = observe
        self.assertEqual((await self.dispatch())['status'], 'finished')
        self.assertEqual(len(self.starts), 2)

    async def test_transient_revalidation_of_waiting_retry_does_not_report_failure(self):
        from telegram_integration.contracts import ChatBusy

        async def busy(*args, **kwargs):
            raise ChatBusy('Desktop active')

        await self.dispatch()
        await self.command()
        run = self.codex.run
        self.codex.run = busy
        self.assertEqual((await self.dispatch())['status'], 'busy')
        self.codex.run = run
        message = self.telegram.message
        reads = 0

        async def unavailable(*args):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise TimeoutError()
            return await message(*args)

        self.telegram.message = unavailable
        self.assertEqual((await self.dispatch())['status'], 'pending')
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertNotEqual(status['requests'][0]['status'], 'blocked')
        await self.dispatch()
        self.assertEqual(len(self.starts), 2)

    async def test_parallel_dispatch_cannot_steal_a_retry_during_validation(self):
        import asyncio
        await self.dispatch()
        await self.command()
        original = self.codex.observe_chat
        validating, release = asyncio.Event(), asyncio.Event()

        async def hold(chat, cwd):
            if not validating.is_set():
                validating.set()
                await release.wait()
            return await original(chat, cwd)
        self.codex.observe_chat = hold
        worker = asyncio.create_task(self.dispatch())
        try:
            await asyncio.wait_for(validating.wait(), 2)
            await self.dispatch()
            self.assertEqual(len(self.starts), 1)
        finally:
            release.set()
            await worker
        self.assertEqual(len(self.starts), 2)

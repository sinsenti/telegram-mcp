import asyncio
import unittest

import test_cancel
from telegram_integration.contracts import RunResult


class ActiveCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await self.complete()
        await test_cancel.CancellationTests.asyncTearDown(self)

    self_id = test_cancel.CancellationTests.self_id
    latest = test_cancel.CancellationTests.latest
    event = test_cancel.CancellationTests.event
    states = test_cancel.CancellationTests.states

    async def asyncSetUp(self):
        await test_cancel.CancellationTests.asyncSetUp(self)
        self.calls = []
        self.ready = asyncio.Event()
        self.finish = asyncio.Event()
        self.result = RunResult('Done', 'Original result', 'owned')

        async def run(chat, cwd, prompt, **kwargs):
            self.codex.runs.append((chat, cwd))
            self.partial = kwargs['output_directory'] / 'draft.txt'
            self.partial.write_text('work')
            await kwargs['on_turn_accepted']('owned')
            self.ready.set()
            await self.finish.wait()
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

        async def interrupt(chat, cwd, turn):
            self.calls.append((chat, cwd, turn))

        self.codex.run = run
        self.codex.interrupt_turn = interrupt
        await self.app.handle(self.event(101, '#codex task'))
        self.worker = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        await asyncio.wait_for(self.ready.wait(), 2)

    async def complete(self):
        self.finish.set()
        return await self.worker

    async def test_ack_only_requests_interruption_of_the_selected_running_turn(self):
        await self.app.handle(self.event(102, '#codex second'))
        await self.app.handle(self.event(103, '#cancel', topic=4, reply=101))
        await self.app.handle(self.event(104, '#cancel'))
        self.assertIn('1. Request 101', self.sent[-1][2])
        self.assertIn('2. Request 102', self.sent[-1][2])
        self.assertFalse(self.calls)
        command = self.event(105, '#cancel', reply=101)
        await self.app.handle(command)
        await self.app.handle(command)
        self.assertEqual(self.calls, [('actual-chat', self.project, 'owned')])
        self.assertIn('Interruption requested', self.sent[-1][2])
        self.assertEqual(await self.states(), [(101, 'running'), (102, 'pending')])

    async def test_terminal_interruption_confirms_stop_preserves_work_and_releases_followups(self):
        from telegram_integration.contracts import TurnInterrupted

        self.result = TurnInterrupted('owned')
        await self.app.handle(self.event(102, '#cancel'))
        task = await self.complete()
        self.assertEqual(await self.states(), [(101, 'cancelled')])
        self.assertEqual(task['turn_id'], 'owned')
        self.assertEqual(self.partial.read_text(), 'work')
        self.assertIn('Interruption confirmed', self.sent[-1][2])
        self.assertEqual(self.sent[-1][0:2] + self.sent[-1][3:], (10, 101, 2))
        self.result = RunResult('Done', 'Next result', 'owned')
        await self.app.handle(self.event(103, '#codex next'))
        followup = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual((followup['chat_id'], followup['run']), ('actual-chat', 2))

    async def test_disconnect_then_recovery_observes_original_turn_without_retrying(self):
        from telegram_integration.application import Application
        from telegram_integration.contracts import TurnObservation

        async def lost(chat, cwd, turn):
            self.calls.append((chat, turn))
            raise ConnectionError('private diagnostics')

        async def observed(chat, cwd, turn):
            self.assertEqual((chat, turn), ('actual-chat', 'owned'))
            return TurnObservation('owned', 'interrupted')

        self.codex.interrupt_turn = lost
        self.codex.observe_turn = observed
        self.result = ConnectionError('private diagnostics')
        await self.app.handle(self.event(102, '#cancel'))
        self.assertIn('Interruption uncertain', self.sent[-1][2])
        await self.complete()
        self.assertEqual(await self.states(), [(101, 'uncertain')])
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog)
        for _ in range(2):
            await self.app.handle({'action': 'recover'})
        self.assertEqual(await self.states(), [(101, 'cancelled')])
        self.assertEqual(self.calls, [('actual-chat', 'owned')])
        self.assertEqual(len(self.codex.runs), 1)
        self.assertEqual(sum('Interruption confirmed' in s[2] for s in self.sent), 1)
        self.assertNotIn('private diagnostics', str(self.sent))

    async def test_completion_wins_race_and_delivers_the_result(self):
        await self.app.handle(self.event(102, '#cancel'))
        await self.complete()
        self.assertTrue(any(reply == 101 and text == 'Done' for _, reply, text, _ in self.sent))
        self.assertEqual(await self.states(), [(101, 'finished')])
        self.assertTrue(any(reply == 101 and topic == 2 and 'completed before interruption' in text
                            for _, reply, text, topic in self.sent))

    async def test_no_live_owner_rejects_interrupt_without_affecting_execution(self):
        from telegram_integration.codex import CodexAppServer

        self.codex.interrupt_turn = CodexAppServer().interrupt_turn
        await self.app.handle(self.event(102, '#cancel'))
        self.assertIn('Interruption rejected', self.sent[-1][2])
        self.assertNotIn('owned', self.sent[-1][2])
        self.assertEqual(await self.states(), [(101, 'running')])
        self.assertEqual((await self.complete())['status'], 'finished')

    async def test_old_confirmation_never_interrupts_a_later_turn(self):
        await self.app.handle(self.event(102, '#cancel', age=301))
        self.assertIn('confirm', self.sent[-1][2])
        prompt = 200 + len(self.sent)
        await self.complete()
        self.finish.clear()
        self.ready.clear()
        await self.app.handle(self.event(103, '#codex next'))
        self.worker = asyncio.create_task(self.app.handle({'action': 'dispatch_pending'}))
        await asyncio.wait_for(self.ready.wait(), 2)
        await self.app.handle(self.event(210, '1', reply=prompt))
        self.assertIn('Interruption rejected', self.sent[-1][2])
        self.assertFalse(self.calls)
        self.assertEqual(await self.states(), [(101, 'finished'), (103, 'running')])

    async def test_confirmation_delivery_recovers_after_telegram_outage(self):
        from telegram_integration.contracts import TurnInterrupted

        self.result = TurnInterrupted('owned')
        await self.app.handle(self.event(102, '#cancel'))
        identity = self.telegram.self_id

        async def offline():
            raise ConnectionError()

        self.telegram.self_id = offline
        await self.complete()
        self.telegram.self_id = identity
        for _ in range(2):
            await self.app.handle({'action': 'recover'})
        self.assertEqual(sum('Interruption confirmed' in s[2] for s in self.sent), 1)
        self.assertEqual(await self.states(), [(101, 'cancelled')])

    async def test_only_confirmed_interruption_releases_topic_for_relinking(self):
        from telegram_integration.contracts import TurnInterrupted

        async def listing(project_id, cwd):
            return [dict(chat_id='replacement', title='New work', project_id=project_id, cwd=str(cwd))]

        self.codex.list_chats = listing
        self.result = TurnInterrupted('owned')
        await self.app.handle(self.event(102, '#cancel'))
        link = dict(action='link', group_id=10, topic_id=2)
        self.assertEqual((await self.app.handle(link))['status'], 'busy')
        await self.complete()
        prompt = await self.app.handle(link)
        result = await self.app.handle(dict(link, choice_id=prompt['choice_id'], choice=1))
        self.assertEqual(result['status'], 'linked', result)

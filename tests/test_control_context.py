"""Application commands, captured task files and offline Telegram/Codex adapters."""
import json
import unittest
from pathlib import Path

import test_commands
from telegram_integration.application import Application
from telegram_integration.contracts import Attachment, Context, InputEvidence, Message, RunResult


class ControlContextTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = test_commands.CommandTests.asyncTearDown
    self_id = test_commands.CommandTests.self_id
    latest = test_commands.CommandTests.latest
    event = test_commands.CommandTests.event

    async def asyncSetUp(self):
        await test_commands.CommandTests.asyncSetUp(self)
        self.history = []
        self.prompts = []

        async def context(group, message, scope, *, upper_bound=None):
            return Context(tuple(m for m in self.history if upper_bound is None or m.message_id <= upper_bound))

        async def send_text(group, reply, text, topic):
            self.sent.append((group, reply, text, topic))
            return str(reply + 1)

        async def run(chat, cwd, prompt, inputs=(), **kwargs):
            self.prompts.append(prompt)
            evidence = tuple(InputEvidence(i.input_id, 'interpreted', 'Read first line') for i in inputs)
            return RunResult('#help is documented', 'Guide', 'turn', evidence)

        self.telegram.context = context
        self.telegram.send_text = send_text
        self.codex.run = run

    async def restart(self):
        await self.app.close()
        self.app = Application(self.root/'db', self.root/'tasks', self.telegram,
                               self.codex, catalog=self.catalog)

    async def request(self, identity, text):
        self.history.append(Message(10, identity, text, topic_id=2))
        await self.app.handle(self.event(identity, text))
        result = await self.app.handle({'action': 'dispatch_pending'})
        self.assertEqual(result['status'], 'finished', result)
        folder, run = Path(result['folder']), result['run']
        self.assertEqual(self.prompts[-1].split('\n\nReturn the result')[0],
                         (folder/f'input-{run}.txt').read_text())
        return json.loads((folder/f'context-{run}.json').read_text())

    async def test_history_filters_controls_before_text_and_attachment_capture(self):
        downloads = []

        async def download(group, message, attachment, stream):
            downloads.append(message)
            stream.write(b'notes')

        self.telegram.download = download
        self.history = [
            Message(10, 101, '#HeLp #codex', True, 2, attachment=Attachment('x', 'control.txt')),
            Message(10, 102, '#helpful notes', True, 2, attachment=Attachment('y', 'notes.txt')),
            Message(10, 103, 'Describe #help', topic_id=2),
            Message(10, 104, '2', topic_id=2),
        ]
        captured = await self.request(105, 'Start #codex')
        self.assertEqual([m['message_id'] for m in captured], [102, 103, 104, 105])
        self.assertEqual(downloads, [102])
        self.assertIn('#helpful notes\n\nDescribe #help\n\n2\n\nStart #codex', self.prompts[0])
        self.assertNotIn('#HeLp', self.prompts[0])

    async def test_followup_retains_results_but_excludes_edited_controls_after_restart(self):
        self.history.append(Message(10, 101, '#link', topic_id=2))
        await self.request(102, '#codex write a guide')
        await self.app.handle(self.event(205, '#help'))
        await self.restart()
        self.history[0] = Message(10, 101, 'edited historical command', topic_id=2)
        self.history.extend([
            Message(10, 103, '#help is documented', topic_id=2),
            Message(10, 205, 'edited query', topic_id=2),
            Message(10, 206, 'edited reply', topic_id=2),
        ])
        captured = await self.request(207, '#codex revise')
        self.assertEqual([m['message_id'] for m in captured], [102, 103, 207])
        self.assertIn('#help is documented', self.prompts[-1])
        self.assertNotIn('edited', self.prompts[-1])

    async def test_control_cannot_be_replayed_as_work_or_selected_manually(self):
        await self.app.handle(self.event(101, '#help'))
        await self.restart()
        replay = await self.app.handle(self.event(101, '#codex do something', kind='history_message'))
        self.assertEqual(replay['status'], 'ignored')
        self.history = [Message(10, 101, '#codex do something', topic_id=2)]
        result = await self.app.handle(dict(action='task', group_id=10, message_id=101, destination='test'))
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual((await self.app.handle({'action': 'dispatch_pending'}))['status'], 'idle')
        self.assertEqual(self.prompts, [])

    async def test_only_direct_numeric_replies_to_control_prompts_are_filtered(self):
        async def listing(project_id, cwd):
            return [dict(chat_id='chat', title='Existing', project_id=project_id, cwd=str(cwd))]

        self.codex.list_chats = listing
        await self.app.handle(self.event(101, '#link'))
        await self.restart()
        self.history = [
            Message(10, 102, self.sent[-1][2], topic_id=2),
            Message(10, 203, '1', topic_id=2, reply_to_id=102),
            Message(10, 204, 'Use 1 as the default', topic_id=2, reply_to_id=102),
            Message(10, 205, '1', topic_id=2, reply_to_id=204),
        ]
        captured = await self.request(206, '#codex write notes')
        self.assertEqual([m['message_id'] for m in captured], [204, 205, 206])

    async def test_manual_link_command_keeps_its_classification_after_edit(self):
        async def listing(project_id, cwd):
            return [dict(chat_id='chat', title='Existing', project_id=project_id, cwd=str(cwd))]

        self.codex.list_chats = listing
        result = await self.app.handle(dict(self.event(101, '#link'), action='chat_command'))
        self.assertEqual(result['status'], 'chat_choice')
        self.history = [Message(10, 101, 'edited command', topic_id=2)]
        captured = await self.request(105, '#codex write notes')
        self.assertEqual([m['message_id'] for m in captured], [105])

    async def test_review_traffic_excluded_across_restart_and_edits(self):
        await self.app.handle(self.event(101, '#approve abc'))
        await self.restart()
        self.history = [
            Message(10, 101, 'edited decision', topic_id=2),
            Message(10, 102, '#reject abc', topic_id=2),
            Message(10, 103, '#permission\nProject: Demo\n#approve abc', topic_id=2),
        ]
        captured = await self.request(104, 'Start #codex')
        self.assertEqual([m['message_id'] for m in captured], [104])

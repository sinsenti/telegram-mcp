import asyncio
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from parallel_support import WorktreeCase

from telegram_integration.contracts import Context, Message


class NamedWorktree(WorktreeCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sent, self.messages = [], {}
        self.checkout = self.root / 'voice-messages'
        # TMPDIR may be mounted noexec.
        executable = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))) / 'fake-orca'
        executable.write_text("""#!/usr/bin/env python3
from pathlib import Path
import sys, subprocess
args = sys.argv[1:]
assert args[:2] == ['worktree','create']
assert '--agent' not in args and '--prompt' not in args
def value(flag): return args[args.index(flag)+1]
assert value('--setup') == 'skip' and '--no-parent' in args
root = Path(value('--repo').removeprefix('path:'))
with (root.parent/'calls').open('a') as f: print(value('--branch'),file=f)
subprocess.run(['git','-C',root,'worktree','add','-q','-b',value('--branch'),root.parent/value('--name'),value('--base-branch')],check=True)
print('{"ok":true}')
""")
        executable.chmod(0o700)
        self.enterContext(patch.dict(os.environ, ORCA_CLI_COMMAND=str(executable)))

        async def send(group, reply, text, topic):
            self.sent.append(text)
            return str(200 + len(self.sent))

        async def message(g, m):
            return self.messages[m]

        async def context(g, m, *args, **kwargs):
            return Context(tuple(self.messages.values()))

        self.telegram.send_text = send
        self.telegram.message = message
        self.telegram.context = context

    async def event(self, m, text, reply=None, topic=4, age=0, **extra):
        self.messages[m] = Message(10, m, text, topic_id=topic, reply_to_id=reply)
        stamp = datetime.now(timezone.utc) - timedelta(seconds=age)
        event = dict(
            action='telegram_event',
            kind='new_message',
            group_id=10,
            topic_id=topic,
            sender_id=77,
            account_id=77,
            message_id=m,
            text=text,
            created_at=stamp.isoformat(),
        )
        return await self.app.handle(dict(event, **extra))

    async def test_confirmation_displays_exact_proposal_and_cancel_creates_nothing(self):
        await self.event(101, '#worktree new voice-messages')
        self.assertTrue(self.sent)
        for part in (
            '10',
            'voice-messages',
            'main',
            'Orca',
            '1',
            '2',
            self.git('rev-parse', '--short', 'HEAD'),
        ):
            self.assertIn(part, self.sent[-1])
        self.assertFalse(self.checkout.exists())
        await self.event(301, '2', 201)
        await self.event(302, '1', 201)
        self.assertFalse(self.checkout.exists())
        self.assertTrue(self.started.empty())

    async def test_confirmation_creates_once_then_next_request_uses_checkout_after_restart(self):
        await self.event(101, '#worktree new voice-messages')
        for m, change in enumerate(
            (
                dict(sender_id=8),
                dict(topic=5),
                dict(edited=True),
                dict(age=600),
                dict(kind='history_message'),
            ),
            301,
        ):
            await self.event(m, '1', 201, **change)
        self.assertFalse(self.checkout.exists())
        result = await self.event(310, '1', 201)
        self.assertTrue(self.checkout.is_dir(), result)
        await self.event(311, '1', 201)
        self.assertTrue(self.started.empty())
        await self.reopen()
        await self.event(312, '#worktree new another')
        await self.event(313, '#codex greet')
        self.release.set()
        result = await self.dispatch()
        self.assertEqual(result['status'], 'finished', result)
        self.assertEqual(result['cwd'], str(self.checkout))
        self.assertEqual((Path(result['folder']) / 'input-1.txt').read_text(), '#codex greet')
        self.assertEqual((self.root / 'calls').read_text(), 'voice-messages\n')

    async def test_unconfirmed_creation_reserves_branch_and_never_falls_back_to_root(self):
        executable = Path(os.environ['ORCA_CLI_COMMAND'])
        executable.write_text(executable.read_text().replace('{"ok":true}', 'lost'))
        await self.event(101, '#worktree new voice-messages')
        result = await self.event(301, '1', 201)
        self.assertEqual(result['status'], 'blocked')
        await self.reopen()
        await self.event(302, '1', 201)
        await self.event(303, '#worktree new second')
        await self.event(304, '1', 203)
        await self.event(305, '#codex greet')
        self.release.set()
        self.assertEqual((await self.dispatch())['status'], 'blocked')
        self.assertEqual((self.root / 'calls').read_text(), 'voice-messages\n')
        self.assertTrue(self.started.empty())

    async def test_changed_base_and_reconnect_invalidate_prompts(self):
        await self.event(101, '#worktree new voice-messages')
        self.git('switch', '-c', 'new-base')
        await self.event(301, '1', 201)
        self.assertFalse(self.checkout.exists())
        await self.event(302, '#worktree new voice-messages')
        await self.app.handle(dict(action='monitor_enable'))
        await self.event(303, '1', 203)
        self.assertFalse(self.checkout.exists())

    async def test_wrong_branch_suffix_does_not_bind_an_unrelated_checkout(self):
        executable = Path(os.environ['ORCA_CLI_COMMAND'])
        executable.write_text(
            executable.read_text().replace(
                "print('{",
                """subprocess.run(['git','-C',root,'worktree','add','-q','-b','voice-messages-2',root.parent/'suffix'],check=True)
print('{""",
            )
        )
        await self.event(101, '#worktree new voice-messages')
        result = await self.event(301, '1', 201)
        self.assertEqual(result['status'], 'blocked')

    async def test_changed_original_proposal_cannot_be_confirmed(self):
        await self.event(101, '#worktree new voice-messages')
        self.messages[101] = Message(10, 101, '#worktree new something-else', topic_id=4)
        await self.event(301, '1', 201)
        self.assertFalse(self.checkout.exists())

    async def test_invalid_names_and_general_topic_never_offer_creation(self):
        for m, name in enumerate(('123', '../other', 'foo/bar', '-force', 'voice extra'), 101):
            await self.event(m, '#worktree new ' + name)
        await self.event(120, '#worktree new voice-messages', topic=1)
        self.assertFalse(any('1 confirms' in text for text in self.sent))

    async def test_confirmation_cutoff_survives_restart_and_excludes_late_history(self):
        await self.event(110, '#worktree new voice-messages')
        self.assertEqual((await self.event(301, '1', 201))['status'], 'bound')
        await self.reopen()
        for message in (105, 290):
            stale = await self.event(message, '#codex old', kind='history_message', age=900)
            self.assertEqual(stale['status'], 'ignored')
        self.assertEqual((await self.event(302, '#codex fresh'))['status'], 'admitted')
        self.release.set()
        result = await self.dispatch()
        self.assertEqual((result['message_id'], result['cwd']), (302, str(self.checkout)))
        self.assertEqual((Path(result['folder']) / 'input-1.txt').read_text(), '#codex fresh')

    async def check_during_creation(self, callback):
        started = asyncio.Event()
        release = asyncio.Event()

        async def handshake(reader, writer):
            started.set()
            await release.wait()
            writer.close()
            await writer.wait_closed()

        executable = Path(os.environ['ORCA_CLI_COMMAND'])
        socket_path = executable.parent / 'barrier'
        executable.write_text(
            executable.read_text().replace(
                'args = sys.argv[1:]',
                """import socket
with socket.socket(socket.AF_UNIX) as barrier:
    barrier.connect(str(Path(__file__).parent / 'barrier'))
    barrier.recv(1)
args = sys.argv[1:]""",
            )
        )
        async with await asyncio.start_unix_server(handshake, socket_path):
            await self.event(101, '#worktree new voice-messages')
            confirmation = asyncio.create_task(self.event(301, '1', 201))
            try:
                await asyncio.wait_for(started.wait(), 3)
                await asyncio.wait_for(callback(), 2)
            finally:
                release.set()
                result = await confirmation
        return result

    async def test_owner_can_queue_next_request_while_orca_is_running(self):
        async def submit():
            accepted = await self.event(302, '#codex now')
            self.assertEqual(accepted['status'], 'admitted')
            self.assertTrue(self.started.empty())

        result = await self.check_during_creation(submit)
        self.assertEqual(result['status'], 'bound')
        self.release.set()
        self.assertEqual((await self.dispatch())['cwd'], str(self.checkout))

    async def test_revoke_during_orca_prevents_binding_and_confirmation_delivery(self):
        async def revoke():
            self.groups = (11, 12, 13)
            await self.app.handle(dict(action='folder_changed'))

        result = await self.check_during_creation(revoke)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.checkout.exists())

    async def test_changed_telegram_account_receives_no_checkout_result(self):
        async def change_account():
            async def other():
                return 88

            self.telegram.self_id = other

        result = await self.check_during_creation(change_account)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(len(self.sent), 1)

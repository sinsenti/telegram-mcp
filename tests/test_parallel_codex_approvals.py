"""Approval state stays on the owning stdio connection across parallel turns."""

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest

from test_approvals import DECISION, PROMPT, server
from telegram_integration.codex import CodexAppServer
from telegram_integration.contracts import TurnInterrupted


class ParallelCodexApprovals(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_with_matching_rpc_and_turn_ids_only_retires_one_review(self):
        # The two subprocesses both use rpc-1, call-1 and turn-actual.
        source = server("""
        print(json.dumps(dict(method='turn/started', params=dict(threadId='chat-actual',
              turn=dict(id='turn-actual', status='inProgress')))), flush=True)
""" + PROMPT + """
        if Path.cwd().name == 'first':
            interrupt = json.loads(next(sys.stdin))
            assert interrupt['method'] == 'turn/interrupt'
            print(json.dumps(dict(id=interrupt['id'], result={})), flush=True)
            print(json.dumps(dict(method='turn/completed', params=dict(threadId='chat-actual',
                  turn=dict(id='turn-actual', status='interrupted')))), flush=True)
            continue
""" + DECISION)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = root / 'server.py'
            script.write_text(source.replace("'chat-actual'", 'Path.cwd().name'))
            codex = CodexAppServer([sys.executable, str(script), 'success'], timeout=5)
            reviewing = asyncio.Queue()
            decisions = {name: asyncio.Future() for name in ('first', 'second')}

            async def review(params):
                chat = params['threadId']
                reviewing.put_nowait(chat)
                return await decisions[chat]

            async def run(name):
                cwd = root / name
                cwd.mkdir()
                async with codex.execution_scope():
                    chat = await codex.create_chat(cwd)
                    return await codex.run(chat, cwd, 'test', project_id='project', on_approval=review)

            async with asyncio.timeout(10):
                first, second = (asyncio.create_task(run(name)) for name in decisions)
                try:
                    self.assertEqual({await reviewing.get(), await reviewing.get()}, set(decisions))
                    await codex.interrupt_turn('first', root / 'first', 'turn-actual')
                    with self.assertRaises(TurnInterrupted):
                        await first
                    self.assertTrue(decisions['first'].cancelled())
                    self.assertFalse(decisions['second'].done())
                    decisions['second'].set_result('accept')
                    self.assertEqual((await second).explanation, 'Done.')
                    self.assertEqual(json.loads((root / 'second' / 'response').read_text()),
                                     {'id': 'rpc-1', 'result': {'decision': 'accept'}})
                finally:
                    first.cancel()
                    second.cancel()
                    await asyncio.gather(first, second, return_exceptions=True)

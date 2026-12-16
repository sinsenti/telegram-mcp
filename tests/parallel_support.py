"""Temporary applications, linked repositories and controlled external turns."""

import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_routing import Catalog, Codex, Telegram

from telegram_integration.application import Application
from telegram_integration.catalog import CodexProject
from telegram_integration.contracts import Context, GroupMetadata, Message, RunResult


class ParallelCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.telegram, self.codex = Telegram(), Codex()
        self.catalog = Catalog(self.root / '10')
        self.app = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)
        self.addAsyncCleanup(self.close_application)

        async def send(group, source, *args):
            return '100' if source is None else '201'

        async def self_id():
            return 77

        async def latest(group):
            return 100

        self.telegram.send_text = self.telegram.send_document = send
        self.telegram.self_id, self.telegram.latest_message_id = self_id, latest
        self.commentary = {}
        self.groups = range(10, 14)
        self.roots = {g: self.root / str(g) for g in self.groups}
        for path in self.roots.values():
            path.mkdir()
        self.catalog.projects = tuple(CodexProject(str(g), str(g), (p,)) for g, p in self.roots.items())

        async def allowed(folder):
            return set(self.groups)

        async def metadata(g):
            return GroupMetadata(g, str(g))

        async def message(g, m):
            return Message(g, m, '#codex greet', topic_id=2)

        async def create(cwd, project_id):
            return 'chat-' + project_id

        async def observe(chat, cwd):
            return dict(chat_id=chat, cwd=str(cwd), project_id=chat[5:])

        self.telegram.allowed_groups = allowed
        self.telegram.group_metadata = metadata
        self.telegram.message = message
        self.codex.create_chat = create
        self.codex.observe_chat = observe
        self.started = asyncio.Queue()
        self.release = asyncio.Event()
        self.workers = []

        async def run(chat, cwd, prompt, **kwargs):
            await kwargs['on_turn_accepted'](chat + '-turn')
            if chat in self.commentary:
                await kwargs['on_commentary'](chat + '-turn', self.commentary[chat])
            self.started.put_nowait(chat)
            await self.release.wait()
            return RunResult('Done', 'Hello', chat + '-turn')

        self.codex.run = run
        await self.app.handle(dict(action='configure', folder_id=8))
        await self.app.handle(dict(action='monitor_enable'))

        async def stop():
            self.release.set()
            await asyncio.gather(*self.workers, return_exceptions=True)

        self.addAsyncCleanup(stop)

    def manual(self, g, app=None):
        return (app or self.app).handle(
            dict(action='task', destination='project', group_id=g, message_id=101)
        )

    async def start(self, command, expected):
        worker = asyncio.create_task(command)
        self.workers.append(worker)
        async with asyncio.timeout(2):
            self.assertEqual(await self.started.get(), expected)
        return worker

    async def admit(self, group, message=101):
        result = await self.app.handle(
            dict(
                action='telegram_event',
                kind='new_message',
                group_id=group,
                topic_id=2,
                message_id=message,
                sender_id=77,
                account_id=77,
                text='#codex greet',
            )
        )
        self.assertEqual(result['status'], 'admitted')

    def dispatch(self):
        return self.app.handle(dict(action='dispatch_pending'))

    async def close_application(self):
        await self.app.close()

    def point_alias(self, group, target):
        path = self.roots[group]
        if path.is_symlink():
            path.unlink()
        else:
            path.rmdir()
        path.symlink_to(target)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ['git', '-C', cwd or self.roots[10], *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def init_repo(self):
        self.git('init', '-b', 'main')
        self.git(
            '-c',
            'user.name=Test',
            '-c',
            'user.email=test@example.invalid',
            'commit',
            '--allow-empty',
            '-m',
            'base',
        )


class WorktreeCase(ParallelCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.init_repo()
        self.chats = []
        self.policy = {}
        for topic in (2, 3):
            branch = 'test-' + str(topic)
            path = self.root / branch
            self.git('worktree', 'add', '-b', branch, path)
            self.chats.append(dict(chat_id=branch, project_id='10', cwd=str(path)))
            self.policy[f'10:{topic}'] = dict(project_id='10', branch=branch, exclusive_resources=[])

        async def listing(project_id, cwd):
            return self.chats

        async def observe(chat, cwd):
            return dict(chat_id=chat, cwd=str(cwd), project_id='10')

        async def message(g, m):
            return Message(g, m, '#codex greet', topic_id=m % 10)

        async def context(g, m, *args, **kwargs):
            return Context((await self.telegram.message(g, m),))

        self.telegram.message = message
        self.telegram.context = context
        self.codex.list_chats = listing
        self.codex.observe_chat = observe
        await self.reopen()

    async def reopen(self):
        await self.app.close()
        (self.root / 'parallelism.json').write_text(json.dumps(dict(worktrees=self.policy)))
        self.app = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)

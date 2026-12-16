"""Substitute only external services in the detached process."""
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import telethon
from telegram_integration import catalog, codex, telegram, progress_client
from telegram_integration.contracts import Message, TurnObservation
import test_routing


class Client:
    def __init__(self, path, *args, **kwargs):
        assert Path(path) == Path.cwd() / '.local' / 'telegram'

    async def connect(self):
        Path('connected').write_text(f'{os.getpid()} {os.getsid(0)}')

    async def disconnect(self):
        Path('disconnected').write_text(str(os.getpid()))

    async def get_me(self): return SimpleNamespace(id=77)
    def add_event_handler(self, *args): pass
    def remove_event_handler(self, *args): pass
    async def catch_up(self): pass
    async def run_until_disconnected(self): await asyncio.Event().wait()


class Telegram(test_routing.Telegram):
    async def self_id(self): return 77
    async def latest_message_id(self, group): return 100

    async def history_page(self, group, after, size):
        if not Path('work').exists():
            return []
        return [dict(kind='history_message', sender_id=77, group_id=group,
                     message_id=i, text='#codex greet', created_at='2026-10-12T10:00:00Z')
                for i in [101, 102] if i > after]

    async def message(self, group, message):
        return Message(group, message, '#codex greet', topic_id=2)


class Codex(test_routing.Codex):
    async def observe_turn(self, chat_id, cwd, turn_id):
        Path('observed').write_text(f'{chat_id} {turn_id}')
        return TurnObservation(turn_id, 'inProgress')

    async def run(self, *args, on_turn_accepted, **kwargs):
        await on_turn_accepted('turn-1')
        with Path('turns').open('a') as output:
            print('turn-1', file=output)
        await asyncio.Event().wait()


telethon.TelegramClient = progress_client.TelegramClient = Client
telegram.TelethonAdapter = lambda client: Telegram()
catalog.CodexProjectCatalog = lambda: test_routing.Catalog(Path.cwd())
codex.CodexAppServer = Codex

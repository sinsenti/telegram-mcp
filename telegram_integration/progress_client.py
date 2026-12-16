"""Expose Telegram retry deadlines only to the task performing progress I/O."""
from contextlib import asynccontextmanager
from contextvars import ContextVar

from telethon import TelegramClient as BaseClient


_progress = ContextVar('progress_rpc', default=False)


@asynccontextmanager
async def progress_rpc():
    token = _progress.set(True)
    try:
        yield
    finally:
        _progress.reset(token)


class TelegramClient(BaseClient):
    # Telethon 1.45 ignores the per-call threshold in __call__ and checks the
    # client property on fresh waits. Never mutate the shared client's policy
    # while normal sends or another listener task could be running.
    @property
    def flood_sleep_threshold(self):
        return 0 if _progress.get() else super().flood_sleep_threshold

    @flood_sleep_threshold.setter
    def flood_sleep_threshold(self, value):
        BaseClient.flood_sleep_threshold.fset(self, value)

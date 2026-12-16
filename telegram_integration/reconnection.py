"""One Telegram session at a time, including reconnects after SDK exhaustion."""
import asyncio
import os
import time
from telethon import errors


class TelegramAuthorizationRequired(ValueError):
    """An owner must sign in before monitoring can resume."""


class TelegramConnection:
    def __init__(self, client_factory, *, wait=None, clock=time.time):
        self.client_factory = client_factory
        self.wait = wait or self._wait
        self._wake = asyncio.Event()
        self.clock = clock
        self.outage_seconds = None

        self._delay = 1
        self._outage_start = None

    def network_restored(self):
        self._wake.set()

    async def _wait(self, seconds):
        try:
            async with asyncio.timeout(seconds):
                await self._wake.wait()
        except TimeoutError:
            pass

    def synchronized(self):
        if self._outage_start is not None:
            self.outage_seconds = max(0, self.clock() - self._outage_start)
        self._delay = 1
        self._outage_start = None

    async def run(self, serve, health):
        health.connection(False)
        while True:
            self._wake.clear()
            client = self.client_factory()
            try:
                await client.connect()
                authorized = await client.is_user_authorized()
                health.connection(True, authorized)
                if not authorized:
                    raise TelegramAuthorizationRequired('Connect the Telegram account interactively before starting the listener')
                await serve(client)
            except (errors.UnauthorizedError, errors.AuthKeyNotFound) as exc:
                health.connection(False, False)
                raise TelegramAuthorizationRequired('Connect the Telegram account interactively before starting the listener') from exc
            except (OSError, asyncio.IncompleteReadError, errors.ServerError, errors.TimedOutError):
                pass
            finally:
                await client.disconnect()
            health.connection(False)
            if self._outage_start is None:
                self._outage_start = self.clock()
            await self.wait(self._delay)
            self._delay = min(self._delay * 2, 1200)


async def watch_connectivity(restored):
    """NetworkManager is optional. Timed retries also work without it."""
    try:
        monitor = await asyncio.create_subprocess_exec(
            'nmcli', '--colors', 'no', 'monitor', env={'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C'},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return
    try:
        async for line in monitor.stdout:
            if line.strip() in (b"Connectivity is now 'full'",
                                b"Networkmanager is now in the 'connected' state"):
                restored()
    finally:
        if monitor.returncode is None:
            try:
                monitor.terminate()
            except ProcessLookupError:
                pass
        await monitor.wait()

import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from telethon import functions, types
from telegram_integration import listener, reconnection


class Network:
    def __init__(self):
        self.attempts = self.owners = self.peak = 0
        self.failures = 0
        self.synchronized = []
        self.ready = asyncio.Event()
        self.now = 0
        self.delays = []
        self.drops = 0
        self.drop_error = ConnectionError()
        self.offline = asyncio.Event()
        self.authorized = True
        self.failed_reads = 0

    async def wait(self, seconds):
        self.delays.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)

    def client(self):
        network = self

        class Client:
            async def connect(self):
                network.attempts += 1
                network.owners += 1
                network.peak = max(network.owners, network.peak)
                if network.attempts <= network.failures:
                    raise ConnectionError()

            async def disconnect(self):
                network.owners -= 1
                network.offline.set()

            async def is_user_authorized(self):
                return network.authorized

            async def get_me(self):
                return SimpleNamespace(id=getattr(network, "account", 77)) if network.authorized else None

            async def __call__(self, request):
                if not isinstance(request, functions.messages.GetDialogFiltersRequest):
                    raise AssertionError(type(request))
                if network.failed_reads:
                    network.failed_reads -= 1
                    raise ConnectionError()
                self.checked = True
                return SimpleNamespace(filters=[types.DialogFilter(
                    id=2, title=types.TextWithEntities('Codex', []),
                    pinned_peers=[], include_peers=[], exclude_peers=[])])

            def add_event_handler(self, *args): pass
            def remove_event_handler(self, *args): pass

            async def catch_up(self):
                network.synchronized.append(self.checked)

            async def run_until_disconnected(self):
                if network.drops:
                    network.drops -= 1
                    network.now += 300
                    raise network.drop_error
                network.ready.set()
                await asyncio.Future()

        return Client()


class ReconnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.args = SimpleNamespace(state_directory=root.name, folder_id=2, sync_references=False)
        self.network = Network()

    async def run_until_ready(self, wait=None):
        net = self.network
        connection = reconnection.TelegramConnection(net.client, wait=wait or net.wait, clock=lambda: net.now)
        task = asyncio.create_task(listener.run(self.args, connection=connection))
        try:
            await asyncio.wait_for(net.ready.wait(), 2)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(net.owners, 0)
        return connection

    async def test_indefinite_backoff_is_capped_and_one_owner_resumes(self):
        net = self.network
        net.failures = 15
        connection = await self.run_until_ready()
        self.assertEqual(net.delays, [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 1200, 1200, 1200, 1200])
        self.assertEqual(net.synchronized, [True])
        self.assertEqual(net.peak, 1)
        self.assertEqual(connection.outage_seconds, 6847)

    async def test_disconnect_restarts_backoff_and_checks_access_again(self):
        net = self.network
        net.failures = net.drops = 1
        connection = await self.run_until_ready()
        self.assertEqual(net.synchronized, [True, True])
        self.assertEqual(net.delays, [1, 1])
        self.assertEqual(connection.outage_seconds, 1)

    async def test_duplicate_restored_signals_wake_one_retry_and_stop_cancels_wait(self):
        net = self.network
        net.failures = 5
        connection = reconnection.TelegramConnection(net.client, clock=lambda: net.now)
        task = asyncio.create_task(listener.run(self.args, connection=connection))
        try:
            await asyncio.wait_for(net.offline.wait(), 1)
            net.offline.clear()
            net.now += 3600
            connection.network_restored()
            connection.network_restored()
            await asyncio.wait_for(net.offline.wait(), .5)
            await asyncio.sleep(.01)
            self.assertEqual(net.attempts, 2)
            self.assertEqual(net.peak, 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, .5)
        self.assertEqual(net.owners, 0)

    async def test_authorization_loss_is_not_a_transport_retry(self):
        net = self.network
        net.authorized = False
        connection = reconnection.TelegramConnection(net.client, wait=net.wait)
        with self.assertRaises(reconnection.TelegramAuthorizationRequired):
            await listener.run(self.args, connection=connection)
        self.assertEqual((net.attempts, net.owners, net.delays), (1, 0, []))
        from pathlib import Path
        from telegram_integration.health import read_health
        health = read_health(Path(self.args.state_directory))
        self.assertIn("login-qr", health["sign_in_required"]["telegram"])
        net.authorized = True
        await self.run_until_ready()
        self.assertEqual(read_health(Path(self.args.state_directory))["sign_in_required"], {})

    async def test_transient_folder_check_requires_retry_before_sync(self):
        net = self.network
        net.failed_reads = 1
        await self.run_until_ready()
        self.assertEqual(net.delays, [1])
        self.assertEqual(net.synchronized, [True])

    async def test_sdk_incomplete_read_after_suspend_is_a_retriable_disconnect(self):
        net = self.network
        net.drops = 1
        net.drop_error = asyncio.IncompleteReadError(b'', 4)
        async def suspend(delay):
            await net.wait(delay)
            net.now += 3600
        connection = await self.run_until_ready(wait=suspend)
        self.assertEqual(net.synchronized, [True, True])
        self.assertEqual(connection.outage_seconds, 3601)

    async def test_changed_telegram_owner_stops_with_sign_in_instructions(self):
        from pathlib import Path
        from telegram_integration.health import read_health
        await self.run_until_ready()
        self.network.account = 88
        connection = reconnection.TelegramConnection(self.network.client, wait=self.network.wait)
        with self.assertRaises(reconnection.TelegramAuthorizationRequired):
            await listener.run(self.args, connection=connection)
        self.assertIn('original', read_health(Path(self.args.state_directory))['sign_in_required']['telegram'])
        self.assertEqual(self.network.synchronized, [True])

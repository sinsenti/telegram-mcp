import asyncio

from parallel_support import ParallelCase

from telegram_integration.application import Application
from telegram_integration.contracts import Message, RunResult


class Parallel(ParallelCase):
    async def test_manual_capacity_shared_by_clients(self):
        other = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)
        try:
            for g in (10, 11, 12):
                await self.start(self.manual(g), 'chat-' + str(g))
            self.assertEqual((await self.manual(13, other))['status'], 'busy')
            self.release.set()
            self.assertEqual([r['status'] for r in await asyncio.gather(*self.workers)], ['finished'] * 3)
            self.assertEqual((await self.manual(13, other))['status'], 'finished')
        finally:
            await other.close()

    async def test_dispatch_skips_busy_project_and_preserves_chat_order(self):
        await self.admit(10)
        await self.admit(10, 102)
        await self.admit(11)
        await self.start(self.dispatch(), 'chat-10')
        await self.start(self.dispatch(), 'chat-11')
        queue = (await self.app.handle(dict(action='monitor_status')))['requests']
        self.assertEqual([r['status'] for r in queue], ['running', 'pending', 'running'])
        self.release.set()
        first, second = await asyncio.gather(*self.workers)
        follow = await self.dispatch()
        self.assertEqual((follow['task_id'], follow['run']), (first['task_id'], 2))

    async def test_recover_orphan_while_another_owner_is_live(self):
        from telegram_integration.contracts import TurnObservation

        await self.admit(10)
        await self.admit(11)
        lost = await self.start(self.dispatch(), 'chat-10')
        await self.start(self.dispatch(), 'chat-11')
        lost.cancel()
        await asyncio.gather(lost, return_exceptions=True)
        seen = []

        async def observe(chat, cwd, turn):
            seen.append(chat)
            return TurnObservation(turn, 'completed', RunResult('Done', 'Recovered', turn))

        self.codex.observe_turn = observe
        result = await self.app.handle(dict(action='recover'))
        self.assertEqual(seen, ['chat-10'], result)
        queue = (await self.app.handle(dict(action='monitor_status')))['requests']
        self.assertEqual([r['status'] for r in queue], ['finished', 'running'])

    async def test_listener_fills_slots_and_cleans_up_on_disconnect(self):
        from test_worker_recovery import Client

        from telegram_integration.listener import listen

        async def page(*args):
            return []

        self.telegram.history_page = page
        for g in (10, 11, 12):
            await self.admit(g)
        worker = asyncio.create_task(listen(self.app, Client()))
        try:
            async with asyncio.timeout(2):
                self.assertEqual(
                    {await self.started.get() for _ in range(3)}, {'chat-10', 'chat-11', 'chat-12'}
                )
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_state_directory_limit_also_applies_to_default_clients(self):
        (self.root / 'parallelism.json').write_text('{"max_concurrent_tasks":1}')
        other = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)
        try:
            await self.start(self.manual(10), 'chat-10')
            async with asyncio.timeout(1):
                self.assertEqual((await self.manual(11, other))['status'], 'busy')
        finally:
            await other.close()

    async def test_uncertain_project_and_desktop_waiter_do_not_starve_other_projects(self):
        self.release.set()
        await self.admit(10)
        await self.dispatch()
        observe = self.codex.observe_chat

        async def desktop(chat, cwd):
            return dict(await observe(chat, cwd), status={'type': 'active' if chat == 'chat-10' else 'idle'})

        self.codex.observe_chat = desktop
        await self.admit(10, 102)
        await self.admit(10, 103)
        await self.admit(11)
        normal = self.codex.run

        async def lost(chat, *args, **kwargs):
            if chat == 'chat-11':
                raise ConnectionError('lost start')
            return await normal(chat, *args, **kwargs)

        self.codex.run = lost
        self.assertEqual((await self.dispatch())['phase'], 'executing')
        await self.admit(11, 102)
        await self.admit(12)
        self.assertEqual((await self.dispatch())['chat_id'], 'chat-12')
        queue = (await self.app.handle(dict(action='monitor_status')))['requests']
        self.assertEqual(
            [r['status'] for r in queue],
            ['finished', 'pending', 'pending', 'uncertain', 'pending', 'finished'],
        )

    async def test_parallel_commentary_remains_on_each_own_receipt(self):
        edits = {}

        async def send(g, message, text, topic, *, random_id):
            return g + 500

        async def edit(g, message, text):
            edits[g] = text

        self.telegram.send_progress = send
        self.telegram.edit_progress = edit
        self.commentary = {'chat-10': 'Reading.', 'chat-11': 'Writing.'}
        for group in (10, 11):
            await self.admit(group)
            await self.start(self.dispatch(), 'chat-' + str(group))
        self.assertTrue(edits[10].endswith('Reading.'), edits)
        self.assertTrue(edits[11].endswith('Writing.'), edits)

    async def test_alias_nested_and_shared_git_metadata_are_conflicts(self):
        root = self.roots[10]
        self.point_alias(11, root)
        (root / 'nested').mkdir()
        self.point_alias(12, root / 'nested')
        self.init_repo()
        self.git('worktree', 'add', '-b', 'other', self.roots[13])
        await self.start(self.manual(10), 'chat-10')
        for group in (11, 12, 13):
            async with asyncio.timeout(1):
                self.assertEqual((await self.manual(group))['status'], 'busy')

    async def test_stale_dispatch_cannot_replace_waiting_capture(self):
        from telegram_integration.contracts import ChatBusy

        await self.admit(10)
        arrived, release = asyncio.Event(), asyncio.Event()
        message = self.telegram.message

        async def hold(g, m):
            if not arrived.is_set():
                arrived.set()
                await release.wait()
            return await message(g, m)

        self.telegram.message = hold

        async def busy(*args, **kwargs):
            raise ChatBusy('Desktop')

        self.codex.run = busy
        stale = asyncio.create_task(self.dispatch())
        await asyncio.wait_for(arrived.wait(), 2)
        waiting = await self.dispatch()
        release.set()
        await stale
        queue = (await self.app.handle(dict(action='monitor_status')))['requests']
        self.assertEqual((queue[0]['status'], queue[0]['task_id']), ('pending', waiting['task_id']))

    async def test_dispatch_does_not_replay_in_flight_blocker(self):
        await self.admit(10)
        await self.admit(11)
        self.catalog.projects = self.catalog.projects[1:]
        sending, finish = asyncio.Event(), asyncio.Event()
        calls = []

        async def send(group, source, text, topic, *, random_id):
            if group == 10:
                calls.append(random_id)
                if len(calls) == 1:
                    sending.set()
                    await finish.wait()
            return '501'

        self.telegram.send_text = send
        first = asyncio.create_task(self.dispatch())
        try:
            await asyncio.wait_for(sending.wait(), 2)
            await self.start(self.dispatch(), 'chat-11')
            self.assertEqual(len(calls), 1)
        finally:
            finish.set()
            await first

    async def test_manual_cannot_jump_queued_chat(self):
        await self.admit(10)
        self.release.set()
        self.assertEqual((await self.manual(10))['status'], 'busy')
        self.assertEqual((await self.manual(11))['status'], 'finished')

    async def test_changed_alias_during_capture_cannot_move_into_live_project(self):
        await self.start(self.manual(10), 'chat-10')
        path = self.roots[11]
        context = self.telegram.context

        async def change(*args, **kwargs):
            path.rmdir()
            path.symlink_to(self.roots[10])
            return await context(*args, **kwargs)

        self.telegram.context = change
        async with asyncio.timeout(1):
            self.assertEqual((await self.manual(11))['status'], 'blocked')
        self.assertTrue(self.started.empty())

    async def test_unrelated_report_reconciliation_during_live_turn(self):
        original = self.telegram.send_document

        async def fail(group, *args, random_id):
            raise TimeoutError('Lost delivery')

        self.telegram.send_document = fail
        self.release.set()
        report = await self.manual(10)
        self.assertEqual(report['phase'], 'reporting')
        self.release.clear()
        await self.started.get()
        await self.start(self.manual(11), 'chat-11')

        async def restore(*args, random_id):
            return await original(*args)

        self.telegram.send_document = restore
        outcome = await self.app.handle(dict(action='reconcile_reports', task_id=report['task_id']))
        self.assertEqual(outcome['status'], 'finished', outcome)

    async def test_unbound_crash_and_live_claim_recover_independently(self):
        for g in (10, 11):
            await self.admit(g)
        context = self.telegram.context
        captured, proceed = asyncio.Queue(), asyncio.Event()

        async def hold(g, *args, **kwargs):
            captured.put_nowait(g)
            await proceed.wait()
            return await context(g, *args, **kwargs)

        self.telegram.context = hold
        for g in (10, 11):
            self.workers.append(asyncio.create_task(self.dispatch()))
            self.assertEqual(await asyncio.wait_for(captured.get(), 2), g)
        self.workers[0].cancel()
        await asyncio.gather(self.workers[0], return_exceptions=True)
        other = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)
        try:
            await other.handle(dict(action='recover'))
            queue = (await other.handle(dict(action='monitor_status')))['requests']
            self.assertEqual([r['status'] for r in queue], ['pending', 'running'])
        finally:
            proceed.set()
            await other.close()

    async def test_two_recovery_clients_only_one_can_observe_or_deliver(self):
        from telegram_integration.contracts import TurnObservation

        await self.admit(10)
        lost = await self.start(self.dispatch(), 'chat-10')
        lost.cancel()
        await asyncio.gather(lost, return_exceptions=True)
        seen = []
        observing, finish = asyncio.Event(), asyncio.Event()

        async def observe(chat, cwd, turn):
            seen.append(turn)
            observing.set()
            await finish.wait()
            return TurnObservation(turn, 'completed', RunResult('Done', 'Recovered', turn))

        self.codex.observe_turn = observe
        other = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)
        first = asyncio.create_task(self.app.handle(dict(action='recover')))
        try:
            await asyncio.wait_for(observing.wait(), 2)
            result = await asyncio.wait_for(other.handle(dict(action='recover')), 2)
            self.assertEqual(result['status'], 'busy')
        finally:
            finish.set()
            result = await first
            await other.close()
        self.assertEqual(seen, ['chat-10-turn'])
        self.assertEqual(result['tasks'][0]['status'], 'finished')

    async def test_monitor_reports_capacity_and_live_manual_owners(self):
        await self.start(self.manual(10), 'chat-10')
        await self.admit(11)
        await self.start(self.dispatch(), 'chat-11')
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertEqual(status['capacity'], dict(limit=3, active=2))

    async def test_unresolved_sibling_does_not_abort_recovery_of_other_delivery(self):
        from telegram_integration.contracts import TurnObservation

        self.release.set()
        await self.manual(10)

        async def message(g, m):
            return Message(g, m, '#codex greet', topic_id=3)

        from telegram_integration.contracts import Context

        async def context(g, m, *args, **kwargs):
            return Context((await message(g, m),))

        self.telegram.message, self.telegram.context = message, context

        async def create(*args, **kwargs):
            return 'lost-10'

        self.codex.create_chat = create

        async def lost(*args, **kwargs):
            raise ConnectionError()

        normal = self.codex.run
        self.codex.run = lost
        await self.manual(10)
        self.codex.run = normal

        async def other(*args, **kwargs):
            return 'chat-11'

        self.codex.create_chat = other

        async def fail(*args, random_id):
            raise TimeoutError()

        self.telegram.send_document = fail
        blocked = await self.manual(11)

        async def send(*args, random_id):
            return '800'

        async def find(*args):
            return TurnObservation(None, 'unknown')

        self.telegram.send_document = send
        self.codex.find_turn = find
        result = await self.app.handle(dict(action='recover'))
        self.assertIn(
            blocked['task_id'],
            [r['task_id'] for r in result.get('tasks', []) if r['status'] == 'finished'],
            result,
        )

    async def test_listener_replaces_failed_extra_worker_while_primary_is_busy(self):
        from test_worker_recovery import Client

        from telegram_integration.health import ListenerHealth
        from telegram_integration.listener import listen

        (self.root / 'parallelism.json').write_text('{"max_concurrent_tasks":2}')
        await self.app.close()
        self.app = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)

        async def page(*args):
            return []

        self.telegram.history_page = page
        await self.admit(10)
        await self.admit(11)
        message = self.telegram.message
        failed = asyncio.Event()

        async def fail_once(g, m):
            if g == 11 and not failed.is_set():
                failed.set()
                raise asyncio.CancelledError
            return await message(g, m)

        self.telegram.message = fail_once
        ticks = asyncio.Queue()

        async def tick(seconds):
            await ticks.get()

        health = ListenerHealth(self.root, sleep=tick)
        worker = asyncio.create_task(listen(self.app, Client(), health=health))
        watch = asyncio.create_task(health.watch())
        try:
            async with asyncio.timeout(2):
                self.assertEqual(await self.started.get(), 'chat-10')
                await failed.wait()
                ticks.put_nowait(1)
                self.assertEqual(await self.started.get(), 'chat-11')
        finally:
            worker.cancel()
            watch.cancel()
            await asyncio.gather(worker, watch, return_exceptions=True)

    async def test_process_death_releases_only_unbound_claim_and_keeps_other_turn_live(self):
        import sys

        await self.admit(10)
        await self.admit(11)
        script = """
import asyncio, sys
from pathlib import Path
from test_routing import Telegram, Codex
from telegram_integration.application import Application
from telegram_integration.catalog import CodexProject
from telegram_integration.contracts import GroupMetadata, Message

async def main():
    root = Path(sys.argv[1])
    class Remote(Telegram):
        async def allowed_groups(self, folder): return {10,11,12,13}
        async def self_id(self): return 77
        async def group_metadata(self, group): return GroupMetadata(group,str(group))
        async def message(self,g,m): return Message(g,m,'#codex greet',topic_id=2)
        async def context(self,*args,**kwargs):
            print('claimed',flush=True)
            await asyncio.Future()
    class Projects:
        def refresh(self):
            return [CodexProject(str(g),str(g),(root/str(g),)) for g in (10,11)]
    app = Application(root/'db',root/'tasks',Remote(),Codex(),Projects())
    await app.handle(dict(action='dispatch_pending'))
asyncio.run(main())
"""
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            '-c',
            "import sys; sys.path.insert(0,'tests')\n" + script,
            str(self.root),
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            self.assertEqual(await asyncio.wait_for(child.stdout.readline(), 5), b'claimed\n')
            await self.start(self.dispatch(), 'chat-11')
            await self.app.handle(dict(action='recover'))
            status = await self.app.handle(dict(action='monitor_status'))
            self.assertEqual(status['capacity']['active'], 2)
            self.assertEqual([r['status'] for r in status['requests']], ['running', 'running'])
        finally:
            if child.returncode is None:
                child.kill()
            await child.wait()
        await self.app.handle(dict(action='recover'))
        await self.start(self.dispatch(), 'chat-10')

    async def test_removal_interrupts_only_affected_turn_and_preserves_other_delivery(self):
        interrupted = []

        async def interrupt(chat, cwd, turn):
            interrupted.append((chat, turn))

        self.codex.interrupt_turn = interrupt
        for g in (10, 11):
            await self.admit(g)
            await self.start(self.dispatch(), 'chat-' + str(g))
        self.groups = (11, 12, 13)
        await self.app.handle(dict(action='folder_changed'))
        self.release.set()
        await asyncio.gather(*self.workers)
        self.assertEqual(interrupted, [('chat-10', 'chat-10-turn')])
        status = await self.app.handle(dict(action='monitor_status'))
        self.assertEqual([r['status'] for r in status['requests']], ['paused', 'finished'])

    async def test_desktop_waiter_protects_checkout_from_a_different_chat(self):
        from telegram_integration.contracts import Context

        self.release.set()
        await self.admit(10)
        await self.dispatch()

        async def message(g, m):
            return Message(g, m, '#codex greet', topic_id=3 if m == 103 else 2)

        async def context(g, m, *args, **kwargs):
            return Context((await message(g, m),))

        self.telegram.message, self.telegram.context = message, context
        observe = self.codex.observe_chat

        async def desktop(chat, cwd):
            return dict(await observe(chat, cwd), status={'type': 'active'})

        self.codex.observe_chat = desktop
        await self.admit(10, 102)
        await self.app.handle(
            dict(
                action='telegram_event',
                kind='new_message',
                group_id=10,
                topic_id=3,
                message_id=103,
                sender_id=77,
                account_id=77,
                text='#codex greet',
            )
        )
        await self.admit(11)
        result = await self.dispatch()
        self.assertEqual(result.get('group_id'), 11, result)

    async def move_alias_after_lost_turn(self):
        self.point_alias(10, self.roots[11])
        lost = await self.start(self.manual(10), 'chat-10')
        lost.cancel()
        await asyncio.gather(lost, return_exceptions=True)
        self.point_alias(10, self.roots[12])
        self.release.set()

    async def test_lost_turn_retains_original_checkout_after_alias_moves(self):
        await self.move_alias_after_lost_turn()
        self.assertEqual((await self.manual(11))['status'], 'blocked')

    async def test_observation_cannot_release_an_orphans_original_path(self):
        await self.move_alias_after_lost_turn()
        observed, finish = asyncio.Event(), asyncio.Event()

        async def hold(*args):
            observed.set()
            await finish.wait()
            raise ConnectionError

        self.codex.observe_turn = hold
        recovery = asyncio.create_task(self.app.handle(dict(action='recover')))
        try:
            await asyncio.wait_for(observed.wait(), 2)
            self.assertIn((await self.manual(11))['status'], ('busy', 'blocked'))
            self.assertIn((await self.manual(12))['status'], ('busy', 'blocked'))
            self.assertEqual((await self.manual(13))['status'], 'finished')
        finally:
            finish.set()
            await recovery

    async def test_project_overlapping_another_task_folder_cannot_start(self):
        await self.admit(10)
        await self.start(self.dispatch(), 'chat-10')
        request = (await self.app.handle(dict(action='monitor_status')))['requests'][0]
        task = await self.app.handle(dict(action='status', task_id=request['task_id']))
        self.point_alias(11, task['folder'])
        async with asyncio.timeout(2):
            self.assertEqual((await self.manual(11))['status'], 'busy')

    async def wait_for_desktop_alias(self):
        self.point_alias(10, self.roots[11])
        self.release.set()
        await self.admit(10)
        await self.dispatch()
        observe = self.codex.observe_chat

        async def desktop(chat, cwd):
            return dict(await observe(chat, cwd), status={'type': 'active' if chat == 'chat-10' else 'idle'})

        self.codex.observe_chat = desktop
        await self.admit(10, 102)
        self.assertEqual((await self.dispatch())['status'], 'busy')

    async def test_interrupted_desktop_probe_preserves_writer_until_recovery(self):
        await self.wait_for_desktop_alias()
        probing = asyncio.Event()

        async def hold(chat, cwd):
            probing.set()
            await asyncio.Event().wait()

        observe = self.codex.observe_chat
        self.codex.observe_chat = hold
        worker = asyncio.create_task(self.dispatch())
        try:
            await asyncio.wait_for(probing.wait(), 2)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self.codex.observe_chat = observe
        self.point_alias(10, self.roots[12])
        self.assertEqual((await self.manual(11))['status'], 'busy')

        self.point_alias(10, self.roots[11])
        await self.app.handle(dict(action='recover'))
        queue = (await self.app.handle(dict(action='monitor_status')))['requests']
        self.assertEqual(queue[-1]['status'], 'pending')

    async def test_desktop_alias_reserves_original_and_current_checkout_after_restart(self):
        await self.wait_for_desktop_alias()
        self.point_alias(10, self.roots[12])
        await self.app.close()
        self.app = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)
        self.assertEqual((await self.manual(11))['status'], 'busy')
        self.assertEqual((await self.manual(12))['status'], 'busy')
        self.assertEqual((await self.manual(13))['status'], 'finished')

    async def test_unavailable_group_does_not_starve_an_independent_request(self):
        await self.admit(10)
        await self.admit(10, 102)
        await self.admit(11)
        message = self.telegram.message

        async def unavailable(group, identity):
            if (group, identity) == (10, 101):
                raise ConnectionError
            return await message(group, identity)

        self.telegram.message = unavailable
        self.release.set()
        result = await self.dispatch()
        self.assertEqual(result.get('group_id'), 11, result)
        queue = (await self.app.handle(dict(action='monitor_status')))['requests']
        self.assertEqual([r['status'] for r in queue], ['pending', 'pending', 'finished'])

    async def test_idle_client_distinguishes_live_and_abandoned_turns(self):
        await self.admit(10)
        worker = await self.start(self.dispatch(), 'chat-10')
        other = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)
        self.addAsyncCleanup(other.close)
        self.assertEqual((await other.handle(dict(action='dispatch_pending')))['status'], 'idle')
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual((await other.handle(dict(action='dispatch_pending')))['status'], 'blocked')

    async def test_git_lookup_for_a_waiter_does_not_hold_up_admission(self):
        self.git('init', '-q')
        self.release.set()
        await self.admit(10)
        await self.dispatch()
        observe = self.codex.observe_chat

        async def desktop(chat, cwd):
            return dict(await observe(chat, cwd), status={'type': 'active' if chat == 'chat-10' else 'idle'})

        self.codex.observe_chat = desktop
        await self.admit(10, 102)
        self.assertEqual((await self.dispatch())['status'], 'busy')
        other = Application(self.root / 'db', self.root / 'tasks', self.telegram, self.codex, self.catalog)
        self.addAsyncCleanup(other.close)
        await self.during_git(self.manual(11, other), lambda: self.admit(12))

    async def test_revocation_during_final_git_check_prevents_turn(self):
        self.init_repo()
        self.release.set()
        created = False
        create = self.codex.create_chat

        async def mark_created(*args, **kwargs):
            nonlocal created
            created = True
            return await create(*args, **kwargs)

        async def revoke():
            self.groups = range(11, 14)
            await self.app.handle(dict(action='folder_changed'))

        self.codex.create_chat = mark_created
        await self.during_git(self.manual(10), revoke, lambda: created)
        self.assertTrue(self.started.empty())

    async def during_git(self, command, action, ready=lambda: True):
        import subprocess
        import threading
        from unittest.mock import patch

        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()
        run = subprocess.run
        released = []

        def slow_git(args, **kwargs):
            if args[0] == 'git' and ready() and not released:
                loop.call_soon_threadsafe(started.set)
                released.append(release.wait(2))
            return run(args, **kwargs)

        with patch('subprocess.run', slow_git):
            worker = asyncio.create_task(command)
            try:
                await asyncio.wait_for(started.wait(), 4)
                await action()
            finally:
                release.set()
                await worker
        self.assertEqual(released, [True])

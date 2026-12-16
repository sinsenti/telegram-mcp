import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import test_control_group
import test_routing
from telegram_integration.approvals import review_text
from telegram_integration.codex import CodexAppServer
from telegram_integration.contracts import Blocked, TurnInterrupted
from telegram_integration.listener import deliver
from test_codex import SERVER


def request(**changes):
    return dict(dict(threadId='chat-actual', turnId='turn-actual', itemId='call-1',
                     startedAtMs=int(time.time()*1000), command="/bin/bash -lc 'git status'", cwd='/work/demo',
                     reason='Bearer SECRET'), **changes)


class ReviewTests(unittest.TestCase):
    def test_complete_review_must_fit_one_telegram_message(self):
        self.assertIsNone(review_text(request(), "🚀" * 2000, "/work/demo", "abc"))

    def test_exact_review_without_untrusted_hints(self):
        text = review_text(request(), 'Demo', '/work/demo', 'abc')
        self.assertEqual(text, """#permission
Project: Demo
Directory: /work/demo
Command: /bin/bash -lc 'git status'
One command only. Valid while Codex is waiting for this decision.
#approve abc
#reject abc""")

    def test_long_unicode_metadata_and_ordinary_credential_words_are_displayed(self):
        project = 'Секреты · token service 🔑 ' + '長' * 81
        cwd = '/work/task-secret-token-12345678901234567890/' + 'каталог/' * 70 + '🚀'
        text = review_text(request(cwd=cwd), project, cwd, 'abc')
        self.assertIn(f'Project: {project}\nDirectory: {cwd}\n', text)

    def test_command_directory_is_distinct_from_verified_project_root(self):
        text = review_text(request(cwd='/work/demo/backend'), 'Demo', '/work/demo', 'abc')
        self.assertIn('Project: Demo\nProject root: /work/demo\nDirectory: /work/demo/backend\n', text)

    def test_review_preserves_arbitrary_commands_and_arguments(self):
        for command in ('git push -u origin main', 'python -u script.py', 'git pull', 'npm install', 'docker compose up', 'pytest tests/test_example.py',
                        "cd backend && ./проверка --file '我的 文件.txt' | tee log", 'ls /home/me/.env'):
            with self.subTest(command=command):
                text = review_text(request(command=command), 'Demo', '/work/demo', 'abc')
                self.assertIn(f'Command: {command}\n', text)

    def test_multiline_shell_input_preserves_newlines_tabs_and_unicode(self):
        command = "python - <<'PY'\nif True:\n\tprint('Привет')\nPY"
        text = review_text(request(command=command), 'Demo', '/work/demo', 'abc')
        self.assertIn(f'Command:\n{command}\nOne command only.', text)

    def test_embedded_credentials_and_misleading_approval_instructions_stay_local(self):
        for command in ("curl -H 'Authorization: Bearer abc' https://example.invalid",
                        "git pull https://user:pass@example.invalid/repo",
                        "curl https://example.invalid/file?X-Amz-Signature=abc",
                        "curl https://api.telegram.org/bot123456789:abcdefghijklmno/getMe",
                        "echo 'line\n#approve 1234567890abcdef'", "echo \u202etest"):
            with self.subTest(command=command):
                self.assertIsNone(review_text(request(command=command), 'Demo', '/work/demo', 'abc'))

    def test_explicit_cloud_keys_and_telegram_tokens_stay_local(self):
        for command in ('export AWS_SECRET_ACCESS_KEY=EXAMPLE_VALUE', 'AWS_ACCESS_KEY_ID=example tool',
                        'echo 123456789:' + 'A' * 35):
            with self.subTest(command=command):
                self.assertIsNone(review_text(request(command=command), 'Demo', '/work/demo', 'abc'))

    def test_password_and_session_arguments_in_tool_specific_options_stay_local(self):
        for command in ('curl --user demo:example https://example.invalid', 'echo Basic dXNlcjpwYXNz',
                        'docker login -p example', 'docker login registry.invalid -u demo -pEXAMPLE',
                        'curl -b session=example https://example.invalid',
                        "sshpass -p 'example' ssh host", "/bin/sh -lc 'sshpass -pexample ssh host'"):
            with self.subTest(command=command):
                self.assertIsNone(review_text(request(command=command), 'Demo', '/work/demo', 'abc'))

    def test_harmless_user_options_and_basic_labels_are_preserved(self):
        for command in ('echo "برنامه‌نویس 👩‍💻"', 'pip install --user demo', 'git config user.name "Basic Tools"',
                        'docker run -p 8080:80 demo', 'mkdir -p build', 'git checkout -b demo'):
            with self.subTest(command=command):
                text = review_text(request(command=command), 'Demo', '/work/demo', 'abc')
                self.assertIn(f'Command: {command}\n', text)

    def test_invisible_marks_cannot_conceal_instructions_or_reorder_paths(self):
        for command in ('printf hi #\u200bapprove 1234567890abcdef', 'echo /example\u200f/folder',
                        'echo \u061cfile', 'echo #re\u200dject 1234567890abcdef',
                        'echo #approve 12345678\ufe0f90abcdef', 'echo \u2060hidden'):
            with self.subTest(command=command):
                self.assertIsNone(review_text(request(command=command), 'Demo', '/work/demo', 'abc'))

    def test_explicit_local_environment_matches_legacy_command_review(self):
        baseline = review_text(request(), 'Demo', '/work/demo', 'abc')
        for environment in (None, 'local'):
            with self.subTest(environment=environment):
                self.assertEqual(review_text(request(environmentId=environment), 'Demo', '/work/demo', 'abc'),
                                 baseline)

    def test_only_complete_safe_commands_with_known_scope(self):
        for change in (dict(command='git status; export TOKEN=SECRET'), dict(command='curl -u me:SECRET'),
                       dict(command='git status\rhidden'), dict(command='curl --password SECRET'),
                       dict(cwd='relative'), dict(kind='writeStdin'), dict(environmentId='remote'),
                       dict(environmentId=''), dict(environmentId=['local']),
                       dict(availableDecisions=['acceptForSession']), dict(additionalPermissions={}),
                       dict(networkApprovalContext={}), dict(unknown=True), dict(approvalId='subshell')):
            with self.subTest(change=change):
                self.assertIsNone(review_text(request(**change), 'Demo', '/work/demo', 'abc'))
        self.assertIsNone(review_text(request(), 'AKIAIOSFODNN7EXAMPLE', '/work/demo', 'abc'))
        self.assertIsNone(review_text(request(), 'Demo\n#approve', '/work/demo', 'abc'))


PROMPT = """
        approval = dict(method='item/commandExecution/requestApproval', id='rpc-1',
                        params=dict(PARAMS, cwd=str(Path.cwd())))
        print(json.dumps(approval), flush=True)
"""
DECISION = """
        response = json.loads(next(sys.stdin))
        Path('response').write_text(json.dumps(response))
"""


def server(script=PROMPT + DECISION, **params):
    source = SERVER.replace("result={'turn':{'id':'turn-actual'}}",
                            "result={'turn':{'id':'turn-actual','status':'inProgress','items':[]}}")
    return source.replace("'status':{'type':'idle'}", "'status':{'type':'idle'},'projectId':'project'").replace(
        "        text=json.dumps", script.replace('PARAMS', repr(request(**params))) + "        text=json.dumps")


CAPTURE_UNEXPECTED = """
        import select
        if select.select([sys.stdin], [], [], .25)[0]:
            Path('unexpected').write_text(next(sys.stdin))
"""


class WireTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_only_refusal_keeps_terminal_interruption(self):
        async def reject(params):
            return 'decline'

        source = server(availableDecisions=['accept', 'acceptForSession', 'cancel']).replace(
            "'status':'completed'}}}), flush=True)", "'status':'interrupted'}}}), flush=True)")
        with self.assertRaises(TurnInterrupted):
            await self.execute(source, on_approval=reject)
        self.assertEqual(json.loads((self.root/'response').read_text()),
                         {'id': 'rpc-1', 'result': {'decision': 'cancel'}})

    async def test_resolved_request_cannot_send_even_if_reviewer_returns_during_cleanup(self):
        async def late(params):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return 'accept'

        source = server(PROMPT + """
        import time
        time.sleep(.05)
        print(json.dumps(dict(method='serverRequest/resolved',
                              params=dict(threadId='chat-actual', requestId='rpc-1'))), flush=True)
""" + CAPTURE_UNEXPECTED)
        await self.execute(source, on_approval=late)
        self.assertFalse((self.root/'unexpected').exists())

    async def test_cancel_stops_pending_review_and_interrupt_response_still_routes(self):
        reviewing = asyncio.Event()
        stopped = asyncio.Event()

        async def waiting(params):
            reviewing.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        source = server("""
        print(json.dumps(dict(method='turn/started', params=dict(threadId='chat-actual',
              turn=dict(id='turn-actual', status='inProgress')))), flush=True)
""" + PROMPT + """
        interrupt = json.loads(next(sys.stdin))
        assert interrupt['method'] == 'turn/interrupt'
        print(json.dumps(dict(id=interrupt['id'], result={})), flush=True)
        print(json.dumps(dict(method='turn/completed', params=dict(threadId='chat-actual',
              turn=dict(id='turn-actual', status='interrupted')))), flush=True)
        continue
""")
        run = asyncio.create_task(self.execute(source, on_approval=waiting))
        await asyncio.wait_for(reviewing.wait(), 2)
        await self.codex.interrupt_turn('chat-actual', self.root, 'turn-actual')
        with self.assertRaises(TurnInterrupted):
            await run
        self.assertTrue(stopped.is_set())

    async def test_idle_limit_is_suspended_while_waiting_for_the_phone(self):
        self.codex.timeout = .25

        async def late(params):
            await asyncio.sleep(.6)
            return 'accept'

        result = await self.execute(server(), on_approval=late)
        self.assertEqual(result.explanation, 'Done.')

    async def test_idle_limit_resumes_after_last_decision(self):
        self.codex.timeout = .25
        source = server(PROMPT + DECISION + """
        import time
        time.sleep(2)
""")
        with self.assertRaisesRegex(Blocked, 'Codex timed out'):
            await asyncio.wait_for(self.execute(source, on_approval=self.accept), 1.5)
        self.assertIn('"accept"', (self.root/'response').read_text())

    async def test_progress_during_review_and_independent_concurrent_replies(self):
        progress = asyncio.Event()
        async def review(params):
            if params['itemId'] == 'call-1':
                await progress.wait()
                return 'accept'
            return 'decline'

        async def update(turn, text):
            if text == 'During review':
                progress.set()

        second = PROMPT.replace('rpc-1', 'rpc-2').replace('cwd=str', "itemId='call-2', cwd=str")
        source = server(PROMPT + second + """
        first = json.loads(next(sys.stdin))
        print(json.dumps(dict(method='item/completed', params=dict(threadId='chat-actual',
              turnId='turn-actual', item=dict(type='agentMessage', phase='commentary',
              text='During review')))), flush=True)
        second = json.loads(next(sys.stdin))
        Path('both').write_text(json.dumps([first, second]))
""")
        result = await self.execute(source, on_approval=review, on_commentary=update)
        self.assertEqual(result.explanation, 'Done.')
        self.assertEqual(json.loads((self.root/'both').read_text()), [
            {'id': 'rpc-2', 'result': {'decision': 'decline'}},
            {'id': 'rpc-1', 'result': {'decision': 'accept'}}])

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.script = self.root / 'server.py'
        self.codex = CodexAppServer([sys.executable, str(self.script), 'success'], timeout=2)
        self.addAsyncCleanup(self.codex.aclose)
        self.reviews = []

    async def accept(self, params):
        self.reviews.append(params['command'])
        return 'accept'

    async def execute(self, source, **options):
        self.script.write_text(source)
        chat = await self.codex.create_chat(self.root)
        return await self.codex.run(chat, self.root, 'test', project_id='project', **options)

    async def test_one_response_on_owning_connection_and_normal_final(self):
        result = await self.execute(server(), on_approval=self.accept)
        self.assertEqual(self.reviews, ["/bin/bash -lc 'git status'"])
        self.assertEqual((self.root/'response').read_text(), '{"id": "rpc-1", "result": {"decision": "accept"}}')
        self.assertEqual(result.explanation, 'Done.')

    async def test_wrong_turn_or_unsupported_grant_cancels_without_review_or_reason(self):
        for params in (dict(turnId='other'), dict(threadId='other'), dict(additionalPermissions={}),
                       dict(command='echo API_KEY=SECRET'), dict(itemId='')):
            with self.subTest(params=params), self.assertRaisesRegex(Blocked, 'permission') as blocked:
                await self.execute(server(**params), on_approval=self.accept)
            self.assertNotIn('SECRET', str(blocked.exception))
            self.assertFalse(self.reviews)

    async def test_completion_or_resolution_revokes_review_while_reader_continues(self):
        for end in ('serverRequest/resolved', 'turn/completed', 'disconnect'):
            stopped = asyncio.Event()
            async def waiting(params):
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            source = server(PROMPT + """
        import time
        time.sleep(.06)
        if END == 'disconnect': sys.exit()
        if END == 'serverRequest/resolved':
            print(json.dumps(dict(method=END, params=dict(threadId='chat-actual', requestId='rpc-1'))), flush=True)
            time.sleep(.06)
""".replace('END', repr(end)))
            if end == 'disconnect':
                with self.assertRaises(Blocked):
                    await self.execute(source, on_approval=waiting)
            else:
                result = await self.execute(source, on_approval=waiting)
                self.assertEqual(result.explanation, 'Done.')
            self.assertTrue(stopped.is_set(), end)

    async def test_completed_item_cannot_be_approved_while_turn_continues(self):
        async def late(params):
            await asyncio.sleep(.1)
            return 'accept'

        source = server(PROMPT + """
        print(json.dumps(dict(method='item/completed', params=dict(threadId='chat-actual',
              turnId='turn-actual', item=dict(type='commandExecution', id='call-1')))), flush=True)
""" + CAPTURE_UNEXPECTED)
        result = await self.execute(source, on_approval=late)
        self.assertEqual(result.explanation, 'Done.')
        self.assertFalse((self.root/'unexpected').exists())

    async def test_unavailable_review_does_not_echo_secret_reason(self):
        with self.assertRaises(Blocked) as blocked:
            await self.execute(server())
        self.assertNotIn('SECRET', str(blocked.exception))

    async def test_terminal_start_response_never_opens_review(self):
        source = server().replace("'status':'inProgress'", "'status':'completed'")
        self.codex.timeout = .3
        with self.assertRaises(Blocked):
            await self.execute(source, on_approval=self.accept)
        self.assertFalse(self.reviews)

    async def test_turn_error_cannot_echo_review_details(self):
        source = server().replace("'status':'completed'}}}), flush=True)",
                                  "'status':'failed','error':{'message':'SECRET'}}}}), flush=True)")
        with self.assertRaises(Blocked) as error:
            await self.execute(source, on_approval=self.accept)
        self.assertNotIn('SECRET', str(error.exception))

    async def test_live_request_remains_approvable_after_an_hour(self):
        started = int(time.time()*1000) - 3600000
        result = await self.execute(server(startedAtMs=started), on_approval=self.accept)
        self.assertEqual(result.explanation, 'Done.')
        self.assertEqual(json.loads((self.root/'response').read_text()),
                         {'id': 'rpc-1', 'result': {'decision': 'accept'}})

    async def test_conflicting_rpc_id_never_authorizes_either_command(self):
        async def pending(params):
            await asyncio.Event().wait()

        with self.assertRaisesRegex(Blocked, 'Ambiguous'):
            await self.execute(server(PROMPT + PROMPT.replace("cwd=str", "command='pwd', cwd=str") + DECISION),
                               on_approval=pending)


def review_token(text):
    return text.split('#approve ')[1].splitlines()[0]


class ListenerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        if hasattr(self, 'work'):
            await self.stop()
        await test_routing.RoutingTests.asyncTearDown(self)

    async def asyncSetUp(self):
        await test_routing.RoutingTests.asyncSetUp(self)
        await test_control_group.ControlGroupTests.setup_control(self)
        self.groups.add(20)
        self.telegram.group = 20
        self.prompt = asyncio.Queue()
        self.source = {}
        self.sequence = 100

        async def send(group, message, text, topic, **kwargs):
            self.sequence += 1
            if kwargs.get('before_rpc'):
                kwargs['before_rpc']()
            self.sent.append((group, text))
            if text.startswith('#permission'):
                self.preview = kwargs.get('no_webpage')
                self.source[group, self.sequence] = SimpleNamespace(
                    id=self.sequence, chat_id=group, sender_id=77, out=True, raw_text=text,
                    date=datetime.now(timezone.utc), edit_date=None, fwd_from=None)
                self.prompt.put_nowait((group, text))
                if hasattr(self, 'ack'):
                    identity = self.sequence
                    await self.ack.wait()
                    return str(identity)
            return str(self.sequence)

        async def current(group, identity):
            return self.source[group, identity]

        self.telegram.send_text = send
        self.telegram.review_message = current
        await self.app.handle(dict(action='monitor_enable'))
        script = self.root/'server.py'
        source = server("""
        print(json.dumps(dict(method='turn/started', params=dict(threadId='chat-actual',
              turn=dict(id='turn-actual', status='inProgress')))), flush=True)
""" + PROMPT + DECISION).replace("'projectId':'project'", "'projectId':'server-help'")
        source = source.replace("Path('server.pid').write_text(str(os.getpid()))", "")
        script.write_text(source.replace("    result={}", """    result={}
    if method=='account/read':
        result={'account':{'type':'chatgpt','email':'owner@example.invalid'}}"""))
        await self.app.close()
        codex = CodexAppServer([sys.executable, str(script), 'success'], timeout=3)
        self.app = test_routing.Application(self.root/'db', self.root/'tasks', self.telegram,
                                            codex, self.catalog, remote_approvals=True)

    async def start(self):
        self.work = asyncio.create_task(self.app.handle(dict(action='task', group_id=20, message_id=3,
                                                             destination='project')))
        delivery = asyncio.create_task(self.prompt.get())
        await asyncio.wait([delivery, self.work], timeout=2, return_when=asyncio.FIRST_COMPLETED)
        if not delivery.done():
            delivery.cancel()
            self.fail(self.work.result() if self.work.done() else 'No review')
        group, text = delivery.result()
        self.assertEqual(group, 10)
        self.assertIn('Project: help\n', text)
        return review_token(text)

    async def stop(self):
        self.work.cancel()
        await asyncio.gather(self.work, return_exceptions=True)

    async def event(self, text, group=10, account=77, kind='new_message', **changes):
        self.sequence += 1
        raw = SimpleNamespace(**dict(dict(id=self.sequence, chat_id=group, sender_id=77, raw_text=text,
                                          date=datetime.now(timezone.utc), edit_date=None, fwd_from=None,
                                          out=True), **changes))
        self.source[group, raw.id] = raw
        return await deliver(self.app, SimpleNamespace(chat_id=group, message=raw), account, kind)

    async def test_owner_approval_reaches_only_live_request_and_result_reaches_project(self):
        token = await self.start()
        await self.event('#approve ' + token)
        result = await self.work
        self.assertEqual(result['status'], 'finished', result)
        self.assertIn((20, 'Done.'), self.sent)
        self.assertIs(self.preview, True)
        self.assertIn('"accept"', (self.project/'response').read_text())

    async def test_source_edited_since_delivery_cannot_approve(self):
        token = await self.start()
        async def changed(group, identity):
            raw = self.source[group, identity]
            raw.edit_date = raw.date
            return raw
        self.telegram.review_message = changed
        await self.event('#approve ' + token)
        self.assertEqual((await self.work)['status'], 'blocked')

    async def test_control_privacy_rechecked_after_prompt(self):
        token = await self.start()
        self.private = False
        await self.event('#approve ' + token)
        self.assertEqual((await self.work)['status'], 'blocked')

    async def test_project_removed_during_review_prevents_grant(self):
        token = await self.start()
        self.catalog.projects = ()
        await self.event('#approve ' + token)
        self.assertEqual((await self.work)['status'], 'blocked')

    async def test_control_revocation_and_restoration_cannot_revive_token(self):
        token = await self.start()
        self.groups.remove(10)
        await self.app.handle(dict(action='folder_changed'))
        self.groups.add(10)
        await self.app.handle(dict(action='folder_changed'))
        await self.event('#approve ' + token)
        self.assertEqual((await self.work)['status'], 'blocked')

    async def test_ineligible_messages_do_not_decide_a_review(self):
        token = await self.start()
        approval = '#approve ' + token
        for changes in (dict(group=20), dict(sender_id=88), dict(account=88),
                        dict(fwd_from=True), dict(edit_date=True), dict(kind='edited_message'),
                        dict(kind='history_message'), dict(id=102), dict(id=101)):
            self.assertEqual((await self.event(approval, **changes))['status'], 'ignored')
        self.assertEqual((await self.event(approval + ' all'))['status'], 'ignored')
        self.assertEqual((await self.event('#approve ffffffffffffffff'))['status'], 'ignored')
        self.assertFalse(self.work.done())

    async def test_queue_is_available_during_review(self):
        await self.start()

        async def message(group, identity):
            return test_routing.Message(group, identity, '#queue all')
        self.telegram.message = message
        self.assertEqual((await self.event('#queue all'))['status'], 'answered')

    async def test_first_concurrent_decision_wins(self):
        token = await self.start()
        approval = '#approve ' + token
        first, replay = await asyncio.gather(self.event('#reject ' + token), self.event(approval))
        self.assertEqual([first['status'], replay['status']], ['received', 'ignored'])
        self.assertEqual((await self.work)['status'], 'finished')
        self.assertIn('"decline"', (self.project/'response').read_text())

    async def test_decision_cannot_be_replayed_after_completion(self):
        token = await self.start()
        approval = '#approve ' + token
        await self.event(approval)
        await self.work
        self.assertEqual((await self.event(approval))['status'], 'ignored')

    async def test_tampered_review_cannot_authorize_original_command(self):
        token = await self.start()
        self.source[10, self.sequence].raw_text = 'Something else'
        await self.event('#approve ' + token)
        self.assertEqual((await self.work)['status'], 'blocked')

    async def test_decision_seen_in_history_cannot_be_replayed_as_new(self):
        token = await self.start()
        self.assertEqual((await self.event('#approve ' + token, kind='history_message'))['status'], 'ignored')
        duplicate = await self.event('#approve ' + token, id=self.sequence)
        self.assertEqual(duplicate['status'], 'ignored')

    async def test_observed_loss_of_privacy_is_terminal_even_after_restoration(self):
        token = await self.start()
        self.private = False
        await self.app.handle(dict(action='monitor_refresh'))
        self.private = True
        await self.app.handle(dict(action='monitor_refresh'))
        await self.event('#approve ' + token)
        self.assertEqual((await self.work)['status'], 'blocked')

    async def test_reply_during_delivery_requires_ack_before_authorizing(self):
        self.ack = asyncio.Event()
        token = await self.start()
        self.assertEqual((await self.event('#approve ' + token))['status'], 'received')
        self.assertFalse((self.project/'response').exists())
        self.ack.set()
        self.assertEqual((await self.work)['status'], 'finished')

    async def test_manual_process_cannot_open_an_unanswerable_review(self):
        await self.app.close()
        self.app = test_routing.Application(self.root/'db', self.root/'tasks', self.telegram,
                                            self.app.codex, self.catalog)
        result = await self.app.handle(dict(action='task', group_id=20, message_id=3, destination='project'))
        self.assertEqual(result['status'], 'blocked')
        self.assertTrue(self.prompt.empty())

    async def test_listener_dispatch_does_not_save_prompt_or_id_in_status_or_task(self):
        async def message(group, identity):
            return test_routing.Message(group, identity, '#codex write a greeting', topic_id=2)

        self.telegram.message = message
        admission = await self.event('#codex write a greeting', group=20)
        self.assertEqual(admission['status'], 'admitted')
        self.work = asyncio.create_task(self.app.handle(dict(action='dispatch_pending')))
        _, text = await asyncio.wait_for(self.prompt.get(), 2)
        token = review_token(text)
        await self.event('#approve ' + token)
        result = await self.work
        self.assertEqual(result['status'], 'finished', result)
        status = await self.app.handle(dict(action='monitor_status'))
        for value in (token, 'SECRET', 'git status'):
            self.assertNotIn(value, json.dumps([status, result]))

    async def test_no_display_if_project_leaves_folder_before_prompt(self):
        async def send_after_access_loss(group, owner):
            self.groups.discard(20)
            return True

        self.telegram.owner_only = send_after_access_loss
        self.work = asyncio.create_task(self.app.handle(dict(action='task', group_id=20, message_id=3,
                                                             destination='project')))
        await asyncio.wait_for(self.work, 2)
        self.assertTrue(self.prompt.empty())
        self.assertEqual((await self.work)['status'], 'paused')

    async def test_control_help_explains_decision_lifetime(self):
        async def message(group, identity):
            return test_routing.Message(group, identity, '#help')
        self.telegram.message = message
        await self.event('#help')
        self.assertIn('#approve <id>', self.sent[-1][1])
        self.assertIn('#reject <id>', self.sent[-1][1])
        self.assertIn('while Codex is waiting', self.sent[-1][1])

    async def test_live_decision_after_long_wait_only_needs_to_postdate_prompt(self):
        token = await self.start()
        self.source[10, self.sequence].date = datetime.fromtimestamp(time.time() - 3600, timezone.utc)
        await self.event('#approve ' + token, date=datetime.fromtimestamp(time.time() - 240, timezone.utc))
        self.assertEqual((await self.work)['status'], 'finished')
        self.assertIn('"accept"', (self.project/'response').read_text())

    async def test_project_rename_preserves_review_for_same_id_and_root(self):
        token = await self.start()
        self.catalog.projects = (test_routing.CodexProject('server-help', 'Новое имя', (self.project,)),)
        await self.event('#approve ' + token)
        self.assertEqual((await self.work)['status'], 'finished')
        self.assertIn('"accept"', (self.project/'response').read_text())

    async def test_real_command_in_subdirectory_round_trips_without_rewriting(self):
        script = self.root/'server.py'
        command = 'docker compose up -d && pytest tests/test_example.py'
        (self.project/'backend').mkdir()
        script.write_text(script.read_text()
                          .replace('cwd=str(Path.cwd())', "command=" + repr(command) + ", cwd=str(Path.cwd()/'backend')"))
        token = await self.start()
        self.assertIn(f'Directory: {self.project}/backend\nCommand: {command}\n', self.sent[-1][1])
        await self.event('#approve ' + token)
        self.assertEqual((await self.work)['status'], 'finished')
        self.assertIn('"accept"', (self.project/'response').read_text())

    async def test_capitalization_and_extra_spaces_do_not_change_owner_intent(self):
        token = await self.start()
        self.assertEqual((await self.event('  #Approve   ' + token + ' '))['status'], 'received')
        self.assertEqual((await self.work)['status'], 'finished')
        self.assertIn('"accept"', (self.project/'response').read_text())

    async def test_edit_observed_during_final_access_check_vetoes_approval(self):
        token = await self.start()
        checking = asyncio.Event()
        resume = asyncio.Event()

        async def verify(group, owner):
            checking.set()
            await resume.wait()
            return True

        self.telegram.owner_only = verify
        await self.event('#approve ' + token)
        message = self.sequence
        await asyncio.wait_for(checking.wait(), 1)
        try:
            await self.event('withdrawn', id=message, kind='edited_message', edit_date=True)
        finally:
            resume.set()
        self.assertEqual((await self.work)['status'], 'blocked')

    async def test_unconfirmed_help_does_not_swallow_rejection(self):
        token = await self.start()
        async def message(group, identity):
            return test_routing.Message(group, identity, '#help')
        async def lost(*args, **kwargs):
            raise TimeoutError()

        self.telegram.message = message
        send = self.telegram.send_text
        self.telegram.send_text = lost
        await self.event('#help')
        self.telegram.send_text = send
        self.assertEqual((await self.event('#reject ' + token))['status'], 'received')
        await asyncio.wait_for(self.work, 2)
        self.assertIn('"decline"', (self.project/'response').read_text())

    async def test_catch_up_removal_of_control_ends_review_without_a_reply(self):
        await self.start()
        async def history(*args):
            return []
        self.telegram.history_page = history
        self.groups.remove(10)
        await self.app.handle(dict(action='monitor_catch_up'))
        self.groups.add(10)
        await self.app.handle(dict(action='monitor_refresh'))
        result = await asyncio.wait_for(self.work, 1)
        self.assertEqual(result['status'], 'blocked')

    async def test_project_loss_during_review_tracks_unsuccessful_turn_interruption(self):
        result = await self.lose_project_access("""
        print(json.dumps(dict(id=interrupt['id'], error=dict(code=-1, message='refused SECRET'))), flush=True)
""")
        self.assertEqual(result['interruption']['status'], 'unresolved')
        self.assertNotIn('SECRET', json.dumps(result))
        self.assertEqual(result['status'], 'paused')

    async def test_project_loss_records_interruption_even_if_server_disconnects(self):
        result = await self.lose_project_access("        sys.exit()\n")
        self.assertEqual(result['interruption']['status'], 'unresolved')

    async def lose_project_access(self, server_reply):
        script = self.root/'server.py'
        script.write_text(script.read_text().replace(DECISION, """
        interrupt = json.loads(next(sys.stdin))
        assert interrupt.get('method') == 'turn/interrupt'
        assert interrupt['params'] == dict(threadId='chat-actual', turnId='turn-actual')
        Path('interrupt').write_text(interrupt['method'])
""" + server_reply + DECISION))
        token = await self.start()
        self.groups.remove(20)
        await self.event('#approve ' + token)
        result = await asyncio.wait_for(self.work, 2)
        self.assertEqual((self.project/'interrupt').read_text(), 'turn/interrupt')
        return result

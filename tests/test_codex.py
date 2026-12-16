import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from telegram_integration.codex import CodexAppServer
from telegram_integration.contracts import Blocked, ChatBusy, InterruptRejected, StartRefused, TurnInterrupted


SERVER = r'''
import json, os, sys
from pathlib import Path
Path('server.pid').write_text(str(os.getpid()))
loaded=False
rollout=Path("rollout.json")
for line in sys.stdin:
    m=json.loads(line)
    if 'id' not in m:
        continue
    method=m.get('method')
    p=m.get('params', {})
    forbidden={'model', 'sandbox', 'sandboxPolicy', 'approvalPolicy', 'approvalsReviewer'}
    if forbidden.intersection(p):
        print(json.dumps({'id':m['id'],'error':{'message':'settings overridden'}}), flush=True)
        continue
    result={}
    if method=='thread/read':
        result={'thread':{'id':'chat-actual','cwd':str(Path.cwd()),'status':{'type':'idle'}}}
    if method=='skills/list':
        result={'data':[{'cwd':str(Path.cwd()),'skills':[],'errors':[]}]}
    if method=='thread/start':
        if sys.argv[-1]=='reject':
            print(json.dumps({'id':m['id'],'error':{'message':'cannot create thread'}}), flush=True)
            continue
        loaded=True
        result={'thread':{'id':'chat-actual'}}
    elif method=='thread/resume':
        if not rollout.exists():
            print(json.dumps({'id':m['id'],'error':{'message':'no rollout found'}}), flush=True)
            continue
        loaded=True
        result={'thread':{'id':'chat-actual'}}
    elif method=='thread/turns/list':
        result={'data':[],'nextCursor':None}
    elif method=='turn/start':
        if not loaded or p['threadId']!='chat-actual':
            raise RuntimeError('wrong chat')
        if sys.argv[-1]=='approval':
            print(json.dumps({'id':99,'method':'item/commandExecution/requestApproval','params':{'threadId':'chat-actual','turnId':'turn-actual','reason':'Needs permission'}}), flush=True)
            continue
        rollout.write_text('materialized')
        result={'turn':{'id':'turn-actual'}}
        print(json.dumps({'method':'item/completed','params':{'threadId':'chat-actual','turnId':'turn-actual','item':{'type':'agentMessage','phase':'commentary','id':'item-2','text':'Working'}}}), flush=True)
    print(json.dumps({'id':m['id'],'result':result}), flush=True)
    if method=='turn/start':
        text=json.dumps({'status':'completed','explanation':'Done.','markdown':'# Result\n\n42'})
        print(json.dumps({'method':'item/completed','params':{'threadId':'chat-actual','turnId':'turn-actual','item':{'type':'agentMessage','phase':'final_answer','text':text}}}), flush=True)
        print(json.dumps({'method':'turn/completed','params':{'threadId':'chat-actual','turn':{'id':'turn-actual','status':'completed'}}}), flush=True)
'''


class CodexAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_assignment_bridges_null_project_only_on_the_owning_first_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder)
            script = cwd / 'server.py'
            script.write_text(SERVER.replace(
                "result={'thread':{'id':'chat-actual'}}",
                "result={'thread':{'id':'chat-actual','cwd':p['cwd'],'projectId':p.get('projectId')}}",
            ).replace("'status':{'type':'idle'}", "'status':{'type':'idle'},'projectId':None"))
            codex = CodexAppServer([sys.executable, str(script), 'success'], timeout=5)
            self.addAsyncCleanup(codex.aclose)
            chat = await codex.create_chat(cwd, project_id='project')
            result = await codex.run(chat, cwd, 'First', project_id='project')
            self.assertEqual(result.status, 'completed')
            with self.assertRaises(StartRefused):
                await codex.run(chat, cwd, 'Resume', project_id='project')

    async def test_first_turn_requires_consistent_creation_and_read_evidence(self):
        for assigned, directory, observed, target in (
            (None, 'cwd', None, 'project'),
            ('project', None, None, 'project'),
            ('foreign', 'cwd', 'project', 'project'),
            ('project', 'other', 'project', 'project'),
            ('project', 'cwd', 'foreign', 'project'),
            ('project', 'cwd', 'missing', 'project'),
            ('project', 'cwd', 'foreign', 'foreign'),
        ):
            with self.subTest(assigned=assigned, directory=directory, observed=observed, target=target):
                with tempfile.TemporaryDirectory() as folder:
                    cwd = Path(folder)
                    script = cwd / 'server.py'
                    creation = dict(id='chat-actual', projectId=assigned,
                                    cwd=str(cwd) if directory == 'cwd' else directory)
                    read = dict(id='chat-actual', cwd=str(cwd), status={'type':'idle'})
                    if observed != 'missing':
                        read['projectId'] = observed
                    script.write_text(SERVER.replace(
                        "result={'thread':{'id':'chat-actual'}}", f"result={{'thread':{creation!r}}}",
                    ).replace(
                        "{'id':'chat-actual','cwd':str(Path.cwd()),'status':{'type':'idle'}}", repr(read)))
                    codex = CodexAppServer([sys.executable, str(script), 'success'], timeout=5)
                    async with codex.execution_scope():
                        with self.assertRaises(Blocked):
                            chat = await codex.create_chat(cwd, project_id='project')
                            await codex.run(chat, cwd, 'First', project_id=target)
                    self.assertFalse((cwd / 'rollout.json').exists())

    async def test_parallel_interruptions_require_the_exact_live_chat_and_turn(self):
        server = SERVER.split("    if method=='turn/start':\n        text=")[0] + r"""
    if method=='turn/start':
        turn = {'id':'turn-actual','status':'inProgress'}
        print(json.dumps({'method':'turn/started','params':{'threadId':'chat-actual','turn':turn}}), flush=True)
    if method=='turn/interrupt':
        assert p == {'threadId':'chat-actual','turnId':'turn-actual'}
        turn = {'id':'turn-actual','status':'interrupted'}
        print(json.dumps({'method':'turn/completed','params':{'threadId':'chat-actual','turn':turn}}), flush=True)
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            script = path / 'server.py'
            script.write_text(server.replace("'chat-actual'", 'Path.cwd().name')
                              .replace("'turn-actual'", "Path.cwd().name + '-turn'"))
            codex = CodexAppServer([sys.executable, str(script), 'success'], timeout=5)
            accepted = asyncio.Queue()

            async def execute(name):
                cwd = path / name
                cwd.mkdir()
                async with codex.execution_scope():
                    chat = await codex.create_chat(cwd)
                    return await codex.run(chat, cwd, 'Work', on_turn_accepted=accepted.put)

            async with asyncio.timeout(10):
                first = asyncio.create_task(execute('first'))
                second = asyncio.create_task(execute('second'))
                self.assertEqual({await accepted.get(), await accepted.get()}, {'first-turn', 'second-turn'})
                with self.assertRaises(ChatBusy):
                    await codex.run('first', path / 'first', 'Duplicate')
                with self.assertRaises(InterruptRejected):
                    await codex.interrupt_turn('first', path / 'first', 'second-turn')
                await codex.interrupt_turn('second', path / 'second', 'second-turn')
                with self.assertRaises(TurnInterrupted):
                    await second
                self.assertTrue(codex.active_turn)
                self.assertTrue(codex.turn_active_for(first))
                self.assertFalse(codex.turn_active_for(second))
                await codex.interrupt_turn('first', path / 'first', 'first-turn')
                with self.assertRaises(TurnInterrupted):
                    await first
                self.assertFalse(codex.active_turn)

    async def test_cancelled_execution_releases_only_its_unstarted_chat(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            other = path / 'other'
            other.mkdir()
            script = path / 'server.py'
            script.write_text(SERVER.replace("'chat-actual'", 'Path.cwd().name'))
            codex = CodexAppServer([sys.executable, str(script), 'success'])
            created = asyncio.Event()

            async def abandoned():
                async with codex.execution_scope():
                    await codex.create_chat(other)
                    created.set()
                    await asyncio.Future()

            async with codex.execution_scope():
                chat = await codex.create_chat(path)
                pending = asyncio.create_task(abandoned())
                await asyncio.wait_for(created.wait(), 5)
                pid = int((other / 'server.pid').read_text())
                with self.assertRaises(ChatBusy):
                    await codex.run('other', other, 'Wrong owner')
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                result = await codex.run(chat, path, 'Write the answer')
                self.assertEqual(result.explanation, 'Done.')

    async def test_only_completed_commentary_for_the_accepted_turn_reaches_progress(self):
        item = dict(type='agentMessage', id='item-1', phase='commentary', text='Private')
        params = dict(threadId='chat-actual', turnId='turn-actual', item=item)
        events = [
            dict(method='item/agentMessage/delta', params=dict(params, delta='Fragment')),
            dict(method='item/started', params=params),
            dict(method='item/completed', params=dict(params, threadId='other')),
            dict(method='item/completed', params=dict(params, turnId='other')),
        ]
        visible = '    解析 `src/认证.py` 中的 token：\n```py\nprint("🔎")\n```\n'
        for change in (dict(type='reasoning'), dict(type='commandExecution'),
                       dict(type='functionCallOutput'), dict(phase=None),
                       dict(phase='partial_answer'), dict(moderation={'moderated': True}),
                       dict(text=visible, memoryCitation={'entries': []}, delivery='async')):
            events.append(dict(method='item/completed', params=dict(params, item=dict(item, **change))))
        server = SERVER.replace("        rollout.write_text", "        Path('prompt').write_text(p['input'][0]['text'])\n        for event in " + repr(events)
                                + ": print(json.dumps(event), flush=True)\n        rollout.write_text")
        updates = []

        async def commentary(turn, text):
            updates.append((turn, text))

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            script = path / 'server.py'
            script.write_text(server)
            codex = CodexAppServer([sys.executable, str(script), 'success'])
            chat = await codex.create_chat(path)
            result = await codex.run(chat, path, 'Write the answer', on_commentary=commentary)
            self.assertEqual(result.explanation, 'Done.')
            self.assertEqual((path / 'prompt').read_text(), 'Write the answer')
            self.assertEqual(updates, [('turn-actual', visible), ('turn-actual', 'Working')])

    async def test_commentary_failure_does_not_lose_completed_result(self):
        async def offline(turn, text):
            raise ConnectionError()

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            script = path / 'server.py'
            script.write_text(SERVER)
            codex = CodexAppServer([sys.executable, str(script), 'success'])
            chat = await codex.create_chat(path)
            result = await codex.run(chat, path, 'Write the answer', on_commentary=offline)
            self.assertEqual(result.explanation, 'Done.')

    async def test_creates_and_resumes_actual_chat_without_permission_overrides(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            script=path/'server.py'
            script.write_text(SERVER)
            codex=CodexAppServer(command=[sys.executable, str(script), 'success'])
            chat=await codex.create_chat(path)
            result=await codex.run(chat, path, 'Write the answer')
            self.assertEqual(chat, 'chat-actual')
            self.assertEqual(result.turn_id, 'turn-actual')
            self.assertEqual(result.explanation, 'Done.')
            self.assertEqual(result.markdown, '# Result\n\n42')
            first_pid=int((path/'server.pid').read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(first_pid,0)
            await codex.aclose()
            resumed=CodexAppServer(command=[sys.executable, str(script), 'success'])
            again=await resumed.run(chat, path, 'Continue the answer')
            self.assertEqual(again.explanation, 'Done.')
            self.assertNotEqual(int((path/'server.pid').read_text()), first_pid)
            await resumed.aclose()

    async def test_permission_decision_is_a_blocker_instead_of_implicit_approval(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            script=path/'server.py'
            script.write_text(SERVER)
            codex=CodexAppServer(command=[sys.executable, str(script), 'approval'])
            chat=await codex.create_chat(path)
            with self.assertRaisesRegex(Blocked, 'requires human attention'):
                await codex.run(chat, path, 'Run a task')
            with self.assertRaises(ProcessLookupError):
                os.kill(int((path/'server.pid').read_text()),0)
            await codex.aclose()

    async def test_shutdown_releases_a_chat_waiting_for_its_first_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            script=path/'server.py'
            script.write_text(SERVER)
            codex=CodexAppServer(command=[sys.executable,str(script),'success'])
            await codex.create_chat(path)
            pid=int((path/'server.pid').read_text())
            os.kill(pid,0)
            await codex.aclose()
            with self.assertRaises(ProcessLookupError):
                os.kill(pid,0)
            await codex.aclose()

    async def test_failed_creation_releases_its_owned_server(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            script=path/'server.py'
            script.write_text(SERVER)
            codex=CodexAppServer(command=[sys.executable,str(script),'reject'])
            with self.assertRaisesRegex(Blocked,'cannot create thread'):
                await codex.create_chat(path)
            with self.assertRaises(ProcessLookupError):
                os.kill(int((path/'server.pid').read_text()),0)
            await codex.aclose()

    async def test_original_manifest_images_skills_and_content_evidence(self):
        from telegram_integration.contracts import TaskInput
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            image=path/'original.png'
            image.write_bytes(b'image fixture; protocol test only')
            server=SERVER.replace("'skills':[]", "'skills':[{'name':'pdf','path':'/tools/pdf/SKILL.md','enabled':True}]")
            server=server.replace("if method=='turn/start':\n        text=", "if method=='turn/start':\n        Path('payload.json').write_text(json.dumps(p))\n        text=")
            server=server.replace("'markdown':'# Result\\n\\n42'", "'markdown':'# Result\\n\\n42','input_evidence':[{'input_id':'photo','outcome':'interpreted','evidence':'Three red squares above two blue circles'},{'input_id':'pdf','outcome':'interpreted','evidence':'Page 2: amber bridge 47'}]")
            script=path/'server.py';script.write_text(server)
            codex=CodexAppServer(command=[sys.executable,str(script),'success'])
            chat=await codex.create_chat(path)
            inputs=(TaskInput('photo',10,42,'p','shape.png','image/png',str(image),'image','hash',5),
                    TaskInput('pdf',10,43,'d','checkpoint.pdf','application/pdf',str(path/'original.pdf'),'pdf','hash',5))
            result=await codex.run(chat,path,'Read originals',inputs=inputs)
            self.assertEqual(result.input_evidence[0].evidence,'Three red squares above two blue circles')
            payload=json.loads((path/'payload.json').read_text())
            self.assertIn({'type':'localImage','path':str(image)},payload['input'])
            self.assertIn({'type':'skill','name':'pdf','path':'/tools/pdf/SKILL.md'},payload['input'])
            self.assertIn('checkpoint.pdf',payload['input'][0]['text'])
            self.assertIn('input_evidence',payload['outputSchema']['required'])

    async def test_generated_file_manifest_and_enabled_creation_skills_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder); outputs=path/'outputs'; outputs.mkdir()
            skills=[{'name':name,'path':f'/tools/{name}/SKILL.md','enabled':True}
                    for name in ('pdf','docx','xlsx','imagegen')]
            skills.append({'name':'documents:documents','path':'/disabled/SKILL.md','enabled':False})
            server=SERVER.replace("'skills':[]", "'skills':"+repr(skills))
            server=server.replace("if method=='turn/start':\n        text=", "if method=='turn/start':\n        Path('payload.json').write_text(json.dumps(p))\n        text=")
            server=server.replace("'markdown':'# Result\\n\\n42'", "'markdown':'# Result\\n\\n42','artifacts':[{'path':'brief.pdf'},{'path':'budget.xlsx'}]")
            script=path/'server.py'; script.write_text(server)
            codex=CodexAppServer([sys.executable,str(script),'success'])
            chat=await codex.create_chat(path)
            result=await codex.run(chat,path,'Create the requested documents',output_directory=outputs)
            self.assertEqual([item.path for item in result.artifacts],['brief.pdf','budget.xlsx'])
            payload=json.loads((path/'payload.json').read_text())
            self.assertIn(str(outputs),payload['input'][0]['text'])
            self.assertIn('artifacts',payload['outputSchema']['required'])
            self.assertEqual({item['name'] for item in payload['input'] if item['type']=='skill'},
                             {'pdf','docx','xlsx','imagegen'})
            await codex.aclose()

    async def test_malformed_file_manifest_blocks_completed_output(self):
        for manifest in ({'path':'brief.pdf'},[{'path':42}],[{'path':'brief.pdf','extra':'ignored'}]):
            with self.subTest(manifest=manifest), tempfile.TemporaryDirectory() as folder:
                path=Path(folder)
                output={'status':'completed','explanation':'Done','markdown':'Summary','artifacts':manifest}
                server=SERVER.replace("text=json.dumps({'status':'completed','explanation':'Done.','markdown':'# Result\\n\\n42'})", 'text='+repr(json.dumps(output)))
                script=path/'server.py'; script.write_text(server)
                codex=CodexAppServer([sys.executable,str(script),'success'])
                chat=await codex.create_chat(path)
                with self.assertRaisesRegex(Blocked,'usable structured result'):
                    await codex.run(chat,path,'Create a document')
                await codex.aclose()

    async def test_application_retains_terminal_wire_result_before_evidence_policy(self):
        invalid=[[],[{'input_id':'unknown','outcome':'interpreted','evidence':'Fact'}],
                 [{'input_id':'10:42:a','outcome':'interpreted','evidence':''}],
                 [{'input_id':'10:42:a','outcome':'interpreted','evidence':'Fact'}]*2,
                 [{'input_id':'10:42:a','outcome':'explicitly_unnecessary','evidence':'Model guessed'}],
                 [{'input_id':'10:42:a','outcome':'unreadable','evidence':'Corrupt original'}]]
        cases=[('completed',evidence) for evidence in invalid]
        cases.append(('blocked',[{'input_id':'10:42:a','outcome':'unreadable','evidence':'Corrupt original'}]))
        for status,evidence in cases:
            with tempfile.TemporaryDirectory() as folder:
                path=Path(folder)
                output={'status':status,'explanation':'Original cannot be used','markdown':'# Summary','input_evidence':evidence}
                server=SERVER.replace("text=json.dumps({'status':'completed','explanation':'Done.','markdown':'# Result\\n\\n42'})",'text='+repr(json.dumps(output)))
                script=path/'server.py';script.write_text(server)
                codex=CodexAppServer(command=[sys.executable,str(script),'success'])
                from telegram_integration.application import Application
                from telegram_integration.contracts import Attachment, Context, Message
                from test_application import Telegram
                telegram=Telegram()
                usable_context=telegram.context
                async def context(group,message,scope):
                    return Context((Message(group,message,'Read original',True,
                        attachment=Attachment('a','note.txt')),))
                async def download(group,message,attachment,file):
                    file.write(b'original')
                telegram.context=context
                telegram.download=download
                app=Application(path/'state.sqlite',path/'tasks',telegram,codex)
                await app.handle({'action':'configure','folder_id':7})
                result=await app.handle({'action':'task','group_id':10,'message_id':42,'destination':'test'})
                self.assertEqual(result['status'],'blocked',result)
                self.assertEqual(result['turn_id'],'turn-actual',result)
                self.assertEqual(result['input_evidence'],evidence)
                self.assertEqual(result['explanation'],'Original cannot be used')
                artifact=json.loads((Path(result['folder'])/'run-result-1.json').read_text())
                self.assertEqual(artifact['input_evidence'],evidence)
                self.assertEqual(artifact['markdown'],'# Summary')
                self.assertEqual(artifact['status'],status)
                self.assertNotIn('document',result)
                self.assertEqual((await app.handle({'action':'status','task_id':result['task_id']}))['turn_id'],'turn-actual')
                # Explicit new request replaces the unusable input, using the same
                # materialized chat through the actual resume wire contract.
                telegram.context=usable_context
                script.write_text(SERVER)
                again=await app.handle({'action':'followup','task_id':result['task_id'],'message_id':43})
                self.assertEqual(again['status'],'finished',again)
                self.assertEqual(again['chat_id'],result['chat_id'])
                self.assertEqual(again['folder'],result['folder'])
                self.assertEqual(again['input_evidence'],[])
                self.assertEqual(artifact,json.loads((Path(result['folder'])/'run-result-1.json').read_text()))
                await app.close()

    async def test_metadata_reads_canonical_name_without_loading_or_starting_turns(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            script=path/'metadata.py'
            script.write_text('''import sys,json
from pathlib import Path
for line in sys.stdin:
    m=json.loads(line)
    if 'id' not in m: continue
    if m['method']=='initialize': result={}
    elif m['method']=='thread/read':
        assert m['params']=={'threadId':'known-chat','includeTurns':False}
        result={'thread':{'id':'known-chat','cwd':str(Path.cwd()),'projectId':None,'name':None,'preview':'Do not use preview as title'}}
    else: raise RuntimeError('Metadata observation must not load or execute chats')
    print(json.dumps({'id':m['id'],'result':result}),flush=True)
''')
            codex=CodexAppServer([sys.executable,str(script)])
            self.assertEqual(await codex.observe_chat('known-chat',path),
                {'chat_id':'known-chat','cwd':str(path),'project_id':None,'name':None,'status':None,'can_accept_direct_input':None})
            await codex.aclose()


class ChatCatalogContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_lists_all_scoped_pages_and_legacy_metadata_without_reading_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            server = r"""
import json,sys
from pathlib import Path
for line in sys.stdin:
    m=json.loads(line)
    if 'id' not in m: continue
    method=m['method']; p=m.get('params',{})
    if method=='initialize': result={}
    elif method=='thread/list':
        assert p['archived'] is False
        if p['projectId']=='project':
            if p['cursor'] is None:
                result={'data':[{'id':'first','name':'First','projectId':'project','cwd':str(Path.cwd())}], 'nextCursor':'page2'}
            else:
                assert p['cursor']=='page2'
                result={'data':[{'id':'second','name':None,'projectId':'project','cwd':str(Path.cwd())}], 'nextCursor':None}
        else:
            assert p['projectId'] is None and p['cwd']==str(Path.cwd())
            result={'data':[{'id':'legacy','name':'Old','projectId':None,'cwd':str(Path.cwd())},
                            {'id':'foreign','name':'Private','projectId':'foreign','cwd':str(Path.cwd())}], 'nextCursor':None}
    else: raise RuntimeError('unexpected content read or write')
    print(json.dumps({'id':m['id'],'result':result}),flush=True)
"""
            script=root/'server.py'; script.write_text(server)
            adapter=CodexAppServer([sys.executable,str(script)])
            chats=await adapter.list_chats('project',root)
            self.assertEqual([(c['chat_id'],c['title']) for c in chats],[('first','First'),('second','second'),('legacy','Old')])
            await adapter.aclose()

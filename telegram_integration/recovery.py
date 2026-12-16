"""Known-progress recovery. Invoked under Application execution ownership.

A saved execution intent is never evidence that starting a replacement is safe.
Only fully captured work with no external intent may enter the normal start path.
"""
import json
from pathlib import Path
from .attachments import digest, owned_directory
from .authorization import check_telegram, check_codex, TELEGRAM_ERRORS, CodexAuthorizationRequired
from . import interruption
from .claims import Occupied, Unresolved
from .reconnection import TELEGRAM_TRANSIENT
from .contracts import TurnInterrupted, Blocked, ChatBusy, RunResult, InputEvidence, TaskInput, ResultArtifact

class Recovery:
    def __init__(self, app):
        self.app=app

    def inputs(self, task):
        inputs=[]
        for item in task.get('inputs',[]):
            if item.get('download_status') != 'preserved':
                raise Blocked('Captured attachment is incomplete; recover the original input manually')
            value=TaskInput(**{key:value for key,value in item.items() if key not in ('download_status','reason')})
            path=Path(value.path)
            owned_directory(path.parent)
            if path.is_symlink() or not path.is_file() or digest(path)!=value.sha256:
                raise Blocked('Captured original changed; automatic recovery cannot replace it')
            inputs.append(value)
        return tuple(inputs)

    def snapshot(self, task):
        folder=Path(task['folder']); owned_directory(folder)
        saved=task.get('snapshot_sha256')
        if not saved:
            raise Blocked('Captured work lacks a verified fixed snapshot; inspect before continuing')
        for name,identity in saved.items():
            path=folder/name
            if path.parent!=folder or path.is_symlink() or not path.is_file() or digest(path)!=identity:
                raise Blocked('Captured task snapshot changed; automatic recovery cannot recapture it')
        return (folder/f"input-{task['run']}.txt").read_text()

    async def observe(self, task):
        app=self.app
        if not task.get('chat_id'):
            raise Blocked('Execution lacks a known chat identity')
        cwd=Path(task.get('cwd',task['folder']))
        if task.get('turn_id'):
            observation=await app.codex.observe_turn(task['chat_id'],cwd,task['turn_id'])
        elif task.get('client_request_id'):
            observation=await app.codex.find_turn(task['chat_id'],cwd,task['client_request_id'])
        else:
            raise Blocked('Execution lacks a known turn or durable correlation identity')
        if task.get('turn_id') and observation.turn_id!=task['turn_id']:
            raise Blocked('Codex recovered a different turn identity')
        if observation.turn_id:
            task['turn_id']=observation.turn_id; app._save(task)
        if observation.result and observation.result.turn_id!=observation.turn_id:
            raise Blocked('Recovered result has a different turn identity')
        return observation

    async def paused(self, task):
        """Read back Codex progress without restoring any revoked authority."""
        if task.get('phase')!='executing': return task
        try:
            observation=await self.observe(task)
            if observation.status=='completed':
                if observation.result:
                    self.app._store_result(task,observation.result)
                else:
                    task.update(phase='terminal_result',terminal_error=observation.reason or 'Completed turn has no recoverable structured result')
            elif observation.status in ('interrupted','failed'):
                task['phase']='terminal_'+observation.status
            task['reason']=observation.reason or 'Access remains paused; known turn is '+observation.status
        except (CodexAuthorizationRequired, *TELEGRAM_ERRORS):
            self.app.monitoring.recovery_due = True
            raise
        except Exception as exc:
            task['reason']=str(exc)
        task['status']='paused'; self.app._save(task)
        return task

    async def validate_route(self, task, *, check_chat=True):
        app=self.app
        app._validate_topic_binding(task)
        if not task.get('project_id'):
            return
        project=await app._project(task['group_id'])
        if project.get('project_id')!=task['project_id']:
            raise Blocked('Saved task destination differs from its current group assignment')
        await app._verify_destination(task,project)
        if check_chat and task.get('chat_id'):
            placement=await app._placement(task)
            if placement['status']=='unresolved': raise Blocked(placement['reason'])

    async def finish_observed(self, task, result):
        # Keep terminal output even when validation blocks delivery.
        await self.validate_route(task,check_chat=False)  # _finish_result checks placement
        self.snapshot(task)
        await self.app._finish_result(task,result,self.inputs(task))

    async def one(self, task):
        app=self.app; phase=task.get('phase')
        task.pop('owner_guidance',None)
        task.pop('observed_running', None)
        try:
            await interruption.report(app, task)
            if task.get('status') == 'cancelled': return task
            if phase=='complete' and task.get('status')=='finished': return task
            if task.get('status')=='paused': return await self.paused(task)
            await app._task_access(task)
            if phase in ('reporting','complete'):
                await self.validate_route(task)
                self.snapshot(task)
                self.inputs(task)
                return await app._deliver_reports(task)
            if phase == 'creating_chat' and task.get('chat_id') and not task.get('client_request_id'):
                # The create response was committed; only the known chat may run.
                task['phase']=phase='captured'; app._save(task)
            if phase == 'captured':
                if (task.get('codex_create_intent') and not task.get('chat_id')) or task.get('client_request_id'):
                    raise Blocked('Captured work has an external intent; reconcile it before continuing')
                text=self.snapshot(task); inputs=self.inputs(task)
                await self.validate_route(task)
                monitored = app.db.execute("""
                    SELECT 1 FROM trigger_requests WHERE group_id=? AND message_id=?
                    AND json_extract(data, '$.task_id')=?
                """, (task['group_id'], task['message_id'], task['task_id'])).fetchone()
                if monitored:
                    try:
                        trigger = await app.monitoring.read_trigger(
                            task['group_id'], task['message_id'], task['topic_id'])
                    except TELEGRAM_TRANSIENT:
                        app.monitoring.recovery_due = True
                        return dict(task, status='pending', reason='Waiting to verify the original request.')
                    if trigger is None:
                        task.update(status='cancelled', reason='Original request withdrawn.')
                        app._save(task)
                        return task
                result=await app._start_captured(task,text,inputs)
                await app._finish_result(task,result,inputs)
            elif phase == 'terminal_result':
                if task.get('terminal_error'): raise Blocked(task['terminal_error'])
                data=json.loads((Path(task['folder'])/f"run-result-{task['run']}.json").read_text())
                data['input_evidence']=tuple(InputEvidence(**item) for item in data.get('input_evidence',[]))
                data['artifacts']=tuple(ResultArtifact(**item) for item in data.get('artifacts',[]))
                result=RunResult(**data)
                if task.get('turn_id') and result.turn_id!=task['turn_id']:
                    raise Blocked('Saved result has a different turn identity')
                await self.finish_observed(task,result)
            elif phase == 'creating_chat':
                task['owner_guidance']='Chat creation is uncertain. Inspect existing Codex chats before deciding whether to retry.'
                raise Blocked('Chat creation outcome is unresolved; no replacement chat will be created')
            elif phase == 'executing':
                observation=await self.observe(task)
                if observation.status in ('inProgress', 'running'):
                    task['observed_running'] = True
                if observation.status=='unknown':
                    task['owner_guidance']='Turn outcome is uncertain. Inspect the original chat before deciding whether to retry.'
                if observation.status=='completed':
                    # Protocol completion is final even if structured output is missing.
                    task['phase']='terminal_result'; app._save(task)
                    if observation.result is None:
                        task['terminal_error']=observation.reason or 'Completed turn has no recoverable structured result'
                        raise Blocked(task['terminal_error'])
                    if observation.result.turn_id!=observation.turn_id:
                        raise Blocked('Recovered result has a different turn identity')
                    # Keep terminal output even when original validation blocks delivery.
                    app._store_result(task,observation.result)
                    await self.finish_observed(task,observation.result)
                elif observation.status == 'interrupted' and task.get('cancel_request'):
                    await interruption.stopped(app, task, observation.turn_id)
                elif observation.status in ('interrupted','failed'):
                    task['phase']='terminal_'+observation.status
                    await interruption.report(app, task)
                    raise Blocked(observation.reason or 'Known turn is '+observation.status+'; inspect retained progress before continuing')
                else:
                    raise Blocked(observation.reason or 'Known turn is still running or cannot be observed; no new turn was started')
            elif phase == 'capturing_inputs':
                raise Blocked('Input capture was interrupted; retain files and inspect incomplete inputs before retrying')
            else:
                raise Blocked(task.get('reason') or 'Task has no automatically recoverable progress')
        except TurnInterrupted as exc:
            await interruption.stopped(app, task, exc.turn_id)
        except ChatBusy:
            return task
        except (CodexAuthorizationRequired, *TELEGRAM_ERRORS):
            self.app.monitoring.recovery_due = True
            raise
        except Exception as exc:
            task.update(status='blocked',reason=str(exc)); app._save(task)
        return task

    async def recover(self, task_id=None):
        app=self.app
        await check_telegram(app)
        app.monitoring.recover_unbound()
        tasks=[app._task(task_id)] if task_id else [json.loads(row[0]) for row in app.db.execute('SELECT data FROM tasks ORDER BY rowid')]
        if any(task.get('phase') in ('captured', 'creating_chat', 'executing') for task in tasks):
            pause = await check_codex(app)
            if pause:
                return dict(pause, status='blocked', tasks=[])
        outcomes=[]
        # Reconcile external intents before admitting captured work to execution.
        tasks.sort(key=lambda task: task.get('phase') not in ('creating_chat','executing'))
        for task in tasks:
            if task.get('phase') is None or task.get('status')=='linked': continue
            try:
                async with app.claims.hold(task, resume=True):
                    # Only dispatch can resume a Desktop waiter after trigger validation.
                    outcome = task if task.get('phase') == 'waiting_for_chat' else await self.one(task)
                    await app.monitoring.record_recovery_outcome(outcome)
                    outcomes.append(outcome)
            except (Occupied, Unresolved):
                continue
        if tasks and not outcomes and any(t.get('phase') for t in tasks):
            return dict(status='busy', tasks=[])
        return {'status':'blocked' if any(t['status'] in ('blocked','paused') for t in outcomes) else 'recovered','tasks':outcomes}

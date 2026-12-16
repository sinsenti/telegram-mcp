"""Durable monitoring policy, called only through Application.handle."""
from contextlib import nullcontext
from enum import StrEnum
import json
import re
import uuid
import fcntl
from .claims import Occupied, Unresolved
from .reconnection import TELEGRAM_TRANSIENT
from .authorization import CodexAuthorizationRequired, check_codex, check_telegram, TELEGRAM_ERRORS, sign_in_required, renewed, TelegramAuthorizationRequired
from .routing_commands import RoutingCommands
from . import commands, request_actions
from .contracts import Blocked, MissingMessage

MARKER = re.compile(r'(?<!\w)#codex(?!\w)', re.IGNORECASE)

class AdmissionDisposition(StrEnum):
    HELD = 'held'
    IGNORED = 'ignored'


class Monitoring:
    def __init__(self, app):
        self.app=app
        self.routing=RoutingCommands(app)
        self.recovery_due=False
        self.request_prompts = {}
        app.db.executescript('''
            CREATE TABLE IF NOT EXISTS monitoring_groups (group_id INTEGER PRIMARY KEY, cutoff INTEGER, status TEXT);
            CREATE TABLE IF NOT EXISTS request_commands (id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS trigger_requests (sequence INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER, group_id INTEGER, message_id INTEGER, data TEXT, status TEXT, UNIQUE(account_id,group_id,message_id));
            CREATE TABLE IF NOT EXISTS discovery_progress (group_id INTEGER PRIMARY KEY, message_id INTEGER);
            CREATE TABLE IF NOT EXISTS held_events (group_id INTEGER, message_id INTEGER, data TEXT, reason TEXT, PRIMARY KEY(group_id,message_id));
            CREATE TABLE IF NOT EXISTS control_messages (group_id INTEGER, message_id INTEGER, PRIMARY KEY(group_id,message_id));
            CREATE TABLE IF NOT EXISTS generated_messages (group_id INTEGER, message_id INTEGER, PRIMARY KEY(group_id,message_id));
            CREATE TABLE IF NOT EXISTS generated_sends (id TEXT PRIMARY KEY, group_id INTEGER, status TEXT);
        ''')

    def ready_owner(self, group):
        row = self.app.db.execute("""
            SELECT value FROM settings WHERE key='monitor_account'
            AND EXISTS (SELECT 1 FROM monitoring_groups WHERE group_id=? AND status='ready')
        """, (group,)).fetchone()
        if not row:
            raise Blocked('Monitoring is not ready for this group')
        return int(row[0])

    def remember_control(self, group, message, *, commit=True):
        with self.app.db if commit else nullcontext():
            return self.app.db.execute('INSERT OR IGNORE INTO control_messages VALUES (?,?)', (group, message)).rowcount == 1

    def is_control(self, group, message):
        return self.app.db.execute('SELECT 1 FROM control_messages WHERE group_id=? AND message_id=?',
                                   (group, message)).fetchone() is not None

    def generated(self, group, message):
        return self.app.db.execute('SELECT 1 FROM generated_messages WHERE group_id=? AND message_id=?',
                                   (group, message)).fetchone() is not None

    def task_messages(self, messages):
        """Keep results even when they quote commands. Remember newly seen controls across edits."""
        selected = []
        with self.app.db:
            for item in messages:
                group, message = item.group_id, item.message_id
                if self.generated(group, message):
                    if self.app.outgoing.is_result(group, message):
                        selected.append(item)
                    continue
                if self.is_control(group, message) or self.app.progress.possible_receipt(item):
                    continue
                selection = (item.reply_to_id and item.text.strip().isdecimal()
                             and self.generated(group, item.reply_to_id)
                             and not self.app.outgoing.is_result(group, item.reply_to_id))
                if MARKER.search(item.text) and not self.app.worktrees.allows_message(group,item.topic_id,message):
                    continue
                if commands.command_name(item.text) or selection:
                    self.remember_control(group, message, commit=False)
                    continue
                selected.append(item)
        return tuple(selected)

    def requires_recovery(self):
        """Only abandoned requests or external intents require a recovery pass."""
        with self.app.db as db:
            db.execute('BEGIN IMMEDIATE')
            live = self.app.claims.live().values()
            sequences = {claim['sequence'] for claim in live}
            tasks = {claim['task'] for claim in live}
            requests = db.execute("""
                SELECT sequence,json_extract(data,'$.task_id') FROM trigger_requests
                WHERE status IN ('running','uncertain')
            """)
            if any(seq not in sequences and task not in tasks for seq,task in requests):
                return True
            return any(task not in tasks for task, in db.execute("""
                SELECT id FROM tasks WHERE json_extract(data,'$.phase') IN ('creating_chat','executing')
            """))

    def bind_task(self, sequence, task):
        """Persist the claimed request's task before any external task effect."""
        app=self.app
        with app.db:
            row=app.db.execute("SELECT group_id,message_id,data FROM trigger_requests WHERE sequence=? AND status='running'",(sequence,)).fetchone()
            if not row or (row[0],row[1]) != (task['group_id'],task['message_id']):
                raise Blocked('Automatic request no longer owns this task source')
            request=json.loads(row[2])
            request['task_id']=task['task_id']
            app.db.execute("UPDATE trigger_requests SET data=? WHERE sequence=? AND status='running'",(json.dumps(request),sequence))

    def update_matching_delivery_outcome(self, task):
        """Finish only the request blocked on this exact recovered task run."""
        if task.get('status') != 'finished' or task.get('phase') != 'complete':
            return
        app=self.app
        with app.db:
            for sequence,data in app.db.execute("SELECT sequence,data FROM trigger_requests WHERE status='blocked'").fetchall():
                request=json.loads(data)
                previous=request.get('outcome',{})
                if (request.get('task_id',previous.get('task_id')) == task['task_id']
                        and previous.get('task_id') == task['task_id']
                        and previous.get('run') == task['run']
                        and previous.get('status') == 'blocked'
                        and previous.get('phase') in ('captured','terminal_result','reporting')):
                    request['outcome']=task
                    app.db.execute("UPDATE trigger_requests SET status='finished',data=? WHERE sequence=? AND status='blocked'",(json.dumps(request),sequence))

    def recover_unbound(self):
        """A claim without a bound task precedes every external task effect."""
        app=self.app
        with app.db:
            app.db.execute('BEGIN IMMEDIATE')
            active = {claim['sequence'] for claim in app.claims.live().values()}
            for sequence,data in app.db.execute("SELECT sequence,data FROM trigger_requests WHERE status='running'").fetchall():
                if sequence not in active and not json.loads(data).get('task_id'):
                    app.db.execute("UPDATE trigger_requests SET status='pending' WHERE sequence=? AND status='running'",(sequence,))

    async def record_recovery_outcome(self, task):
        """Reconcile only the current claimed run; retain historical outcomes."""
        if task.get('status') == 'pending':
            return
        self.update_matching_delivery_outcome(task)
        app=self.app
        with app.db:
            for sequence,data in app.db.execute("SELECT sequence,data FROM trigger_requests WHERE status IN ('running','uncertain')").fetchall():
                request=json.loads(data)
                if request.get('task_id')!=task['task_id']: continue
                previous=request.get('outcome',{})
                if previous.get('run',task['run'])!=task['run']: continue
                status=task['status'] if task.get('status') in ('finished','cancelled') else 'blocked'
                if task.get('phase') == 'waiting_for_chat':
                    status='pending'
                    app.claims.remember_waiter(request,task['task_id'])
                if task.get('phase') in ('creating_chat','executing'): status='uncertain'
                request['outcome']=task
                app.db.execute('UPDATE trigger_requests SET status=?,data=? WHERE sequence=?',(status,json.dumps(request),sequence))

        if task.get('status') == 'blocked' and not task.get('observed_running'):
            await self.reconcile_blockers()

    async def handle(self, c, *, replay=False, commit=True, access_checked=False):
        app=self.app
        if c['action']=='monitor_status':
            return {'status':'monitoring','capacity':app.claims.capacity(),'sign_in_required':sign_in_required(app.db),'control_group':app.control.status(),'catchup_uncertainties':[dict(group_id=g,message_id=m,reason=r) for g,m,r in app.db.execute('SELECT * FROM catchup_uncertainties ORDER BY group_id,message_id')],
                    'catchup_progress':[dict(group_id=g,cutoff=c,message_id=m) for g,c,m in app.db.execute('SELECT * FROM catchup_progress ORDER BY group_id')],
                    'generated_sends':[dict(operation_id=r[0],group_id=r[1],status=r[2]) for r in app.db.execute('SELECT * FROM generated_sends')],
                    'held_events':[dict(group_id=r[0],message_id=r[1],reason=r[2]) for r in app.db.execute('SELECT group_id,message_id,reason FROM held_events')],
                    'discovery_progress':[dict(group_id=r[0],message_id=r[1]) for r in app.db.execute('SELECT * FROM discovery_progress')],
                    'groups':[dict(group_id=r[0],cutoff=r[1],status=r[2]) for r in app.db.execute('SELECT * FROM monitoring_groups')],
                    'requests':[dict(sequence=r[0],group_id=r[1],message_id=r[2],status=r[3],task_id=json.loads(r[4]).get('task_id'),outcome=json.loads(r[4]).get('outcome')) for r in app.db.execute('SELECT sequence,group_id,message_id,status,data FROM trigger_requests ORDER BY sequence')]}
        if c['action'] in ('monitor_enable','monitor_refresh','folder_changed'):
            if c['action']=='monitor_enable':
                self.routing.clear()
                app.worktrees.prompts.clear()
                self.request_prompts.clear()
            folder=app.db.execute("SELECT value FROM settings WHERE key='folder'").fetchone()
            if not folder: raise Blocked('Select a folder before enabling monitoring')
            account=await app.telegram.self_id()
            previous=app.db.execute("SELECT value FROM settings WHERE key='monitor_account'").fetchone()
            if previous and int(previous[0])!=account:
                raise TelegramAuthorizationRequired('Monitoring state belongs to a different Telegram account; use its original session')
            with app.db:
                app.db.execute("INSERT OR REPLACE INTO settings VALUES ('monitor_account',?)",(str(account),))
            renewed(app.db, 'telegram')
            try:
                groups=await app.telegram.allowed_groups(int(folder[0]))
            except Exception:
                app.control.mark_unverified()
                raise
            await app.folder_access.revoke_removed(groups)
            control = app.control.status().get("group_id")
            if control is not None:
                if control in groups:
                    app.folder_access.enable(control)
                try:
                    await app.control.require_access(control)
                except Blocked:
                    groups = groups - {control}
            for group in groups:
                app.folder_access.enable(group)
                row=app.db.execute('SELECT status FROM monitoring_groups WHERE group_id=?',(group,)).fetchone()
                if row and row[0] not in ('disabled','readiness_pending','readiness_uncertain'): continue
                if row and row[0] in ('readiness_pending','readiness_uncertain'):
                    cutoff=app.db.execute('SELECT cutoff FROM monitoring_groups WHERE group_id=?',(group,)).fetchone()[0]
                else:
                    cutoff=await app.telegram.latest_message_id(group)
                    with app.db:
                        app.db.execute('INSERT OR REPLACE INTO monitoring_groups VALUES (?,?,?)',(group,cutoff,'readiness_pending'))
                try:
                    text = ('Codex Control is ready. Send #help for examples.' if app.control.is_group(group)
                            else 'Codex monitoring is ready. Post a fresh #codex request in a topic to start work. Send #help for examples.')
                    ready_id=await app._send_generated('text',group,None,text,None,operation_key=f'readiness:{group}:{cutoff}')
                except Exception:
                    with app.db:
                        app.db.execute("UPDATE monitoring_groups SET status='readiness_uncertain' WHERE group_id=? AND status!='disabled'",(group,))
                    raise
                with app.db:
                    app.db.execute("UPDATE monitoring_groups SET status='ready', cutoff=MAX(cutoff,?) WHERE group_id=? AND status!='disabled'",(int(ready_id),group))
            with app.db:
                for (group,) in app.db.execute('SELECT group_id FROM monitoring_groups').fetchall():
                    if group not in groups:
                        app.db.execute("UPDATE monitoring_groups SET status='disabled' WHERE group_id=?",(group,))
                        app.db.execute("UPDATE trigger_requests SET status='paused' WHERE group_id=? AND status='pending'",(group,))
            if c['action'] in ('monitor_refresh', 'monitor_enable'):
                await app.outgoing.reconcile(controls_only=True)
            if groups and c['action']=='monitor_enable':
                app.progress.retry_after.clear()
                await check_codex(app)
            if c['action']=='monitor_refresh':
                # Defer the pass to the execution owner. Refresh can occur
                # during a turn and must not wait on (or close) its adapter.
                self.recovery_due=True
            return await self.handle({'action':'monitor_status'})
        if c['action']=='telegram_event':
            group=int(c['group_id']); message=int(c['message_id'])
            if not access_checked:
                await app._access(group)
            account=app.db.execute("SELECT value FROM settings WHERE key='monitor_account'").fetchone()
            activation=app.db.execute('SELECT cutoff,status FROM monitoring_groups WHERE group_id=?',(group,)).fetchone()
            command=commands.command_name(c.get('text',''))
            reason=None
            disposition=AdmissionDisposition.IGNORED
            if account and activation and activation[1] in ('readiness_pending','readiness_uncertain'):
                disposition=AdmissionDisposition.HELD
                reason='Readiness outcome is unresolved; waiting for reconciliation'
            elif not account or not activation or activation[1]!='ready': reason='Monitoring is not ready for this group'
            elif c.get('kind') not in ('new_message','history_message'): reason='Edits and historical observations do not prove a fresh request'
            elif c.get('forwarded'): reason='Forwarded content is not a fresh user-authored request'
            elif c.get('edited'): reason='Edited history cannot prove the original request marker'
            elif c.get('sender_id')!=int(account[0]) or c.get('account_id')!=int(account[0]): reason='Request is not authored by the connected user'
            elif message<=activation[0]: reason='Message predates readiness'
            elif self.generated(group, message): reason='Integration-generated message'
            elif command in commands.REVIEWS:
                if app.outgoing.possible_echo(group, c['text']):
                    reason = 'Possible generated decision'
            elif app.db.execute("SELECT 1 FROM generated_sends WHERE group_id=? AND status!='confirmed'",(group,)).fetchone():
                disposition=AdmissionDisposition.HELD
                reason='Unresolved integration send; waiting for reconciliation'
                # Recover outstanding operations before classifying a possible
                # generated echo. Only acknowledged identities release the hold.
                if command == '#retry':
                    self.recovery_due = True
            if command:
                fresh = self.remember_control(group, message, commit=commit)
            marker=not command and not app.control.is_group(group) and bool(MARKER.search(c.get('text','')))
            if command in commands.REVIEWS:
                if not fresh or reason or replay or not commit or c.get('kind') != 'new_message':
                    return {'status': 'ignored'}
                return app.reviews.receive(c)
            if marker and self.is_control(group, message):
                reason = 'Previously observed operational message'
            if reason:
                if disposition is AdmissionDisposition.HELD:
                    with app.db if commit else nullcontext():
                        app.db.execute('INSERT OR IGNORE INTO held_events VALUES (?,?,?,?)',(group,message,json.dumps(c),reason))
                return {'status':disposition.value,'reason':reason}
            # Discovery progress and admission are one commit, including harmless context messages.
            with app.db if commit else nullcontext():
                app.db.execute('INSERT INTO discovery_progress VALUES (?,?) ON CONFLICT(group_id) DO UPDATE SET message_id=MAX(message_id,excluded.message_id)',(group,message))
                if command in commands.READ_ONLY | commands.REQUEST_ACTIONS | {'#project'} and not commit:
                    # Catch-up commits observations and cursors together. Drain
                    # after that transaction so a rejected batch never sends.
                    app.db.execute('INSERT OR IGNORE INTO held_events VALUES (?,?,?,?)',
                                   (group,message,json.dumps(c),'Awaiting command dispatch'))
                    return {'status':'held'}
                if marker and not app.worktrees.allows_message(group,c.get('topic_id'),message):
                    return dict(status='ignored',reason='Request predates worktree confirmation')
                if marker:
                    cursor=app.db.execute('INSERT OR IGNORE INTO trigger_requests(account_id,group_id,message_id,data,status) VALUES (?,?,?,?,?)',(int(account[0]),group,message,json.dumps(c),'pending'))
                    if cursor.rowcount:
                        app.progress.admit(cursor.lastrowid)
                    return {'status':'admitted' if cursor.rowcount else 'duplicate'}
            if command in commands.READ_ONLY:
                return await commands.dispatch(app,c)
            if app.control.is_group(group):
                return {'status':'ignored','reason':'Codex Control is reserved for operations'}
            if not replay and (command == '#worktree' or (app.worktrees.prompts and c.get('text','').strip() in ('1','2'))):
                result = await app.worktrees.handle(c)
                if result is not None:
                    return result
            if command in commands.REQUEST_ACTIONS:
                return await request_actions.dispatch(app, c, command)
            if not replay and self.request_prompts and c.get("text", "").strip().isdecimal():
                result = await request_actions.dispatch(app, c, None)
                if result is not None:
                    return result
            if command == '#project' or (not replay and (command == '#link' or c.get('text','').strip().isdigit())):
                return await self.routing.handle(c)
            return {'status':'ignored','reason':'Ordinary task context'}
        raise Blocked('Unsupported monitoring command')

    async def release_confirmed(self):
        """Drain at most 100 original observations per command, in source order.

        A confirmed outgoing identity permits normal admission again; uncertain
        outcomes still require reconciliation. Reuse freshness, access, activation
        and dedup policy, without replaying interactive chat commands or execution.
        The listener's dispatch ticks also drain known holds after restart.
        """
        app=self.app
        rows=app.db.execute("""
            SELECT group_id,message_id,data FROM held_events AS held
            WHERE NOT EXISTS (
                SELECT 1 FROM generated_sends AS sends
                WHERE sends.group_id=held.group_id AND sends.status!='confirmed'
            ) ORDER BY group_id,message_id LIMIT 100
        """).fetchall()
        for group,message,data in rows:
            try:
                outcome=await self.handle(json.loads(data),replay=True)
            except Exception:
                # Access/transport failures retain the original observation for a
                # later bounded pass; they must not mask a completed send/task.
                continue
            if outcome['status']!='held':
                with app.db:
                    app.db.execute('DELETE FROM held_events WHERE group_id=? AND message_id=?',(group,message))

    def delivery_allowed(self, sequence):
        """A pre-task reply retains its request's revocation boundary."""
        row=self.app.db.execute('SELECT status FROM trigger_requests WHERE sequence=?',(sequence,)).fetchone()
        return bool(row and row[0] != 'paused')

    async def notify_blocker(self, sequence, event):
        """Persist the source-specific outcome before its journaled Telegram effect."""
        path = self.app.execution_path
        with path.with_suffix(f'.blocker-{sequence % 64}.lock').open('a+b') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            await self._notify(sequence, event)

    async def _notify(self, sequence, event):
        app=self.app
        outcome=event['outcome']
        text = 'Codex request blocked. Check the original message and project locally before posting a fresh #codex request.'
        if outcome.get('phase') == 'reporting':
            text = ('Codex finished, but delivery is incomplete. Check #status and reconcile '
                    'the saved result before starting any new work.')
        elif outcome.get('status')=='project_choice':
            text = 'Choose a matching project with #project or assign it locally. Then post a fresh #codex request.'
        elif outcome.get('phase') in ('creating_chat', 'executing'):
            text = 'Codex outcome uncertain. Check #status and inspect the original chat before repeating any work.'
        elif outcome.get('task_id'):
            text = 'Codex request blocked. Check #status and inspect the saved task before retrying.'
        key = f'request:{sequence}:blocker'
        if outcome.get('run'):
            key += f":{outcome['run']}"
        event['blocker_notification']={'operation_key':key,'status':'pending'}
        def save():
            with app.db:
                return app.db.execute("""
                    UPDATE trigger_requests SET data=json_set(data,'$.blocker_notification',json(?))
                    WHERE sequence=? AND status IN ('blocked','uncertain')
                    AND json_extract(data,'$.outcome.run') IS ?
                    AND coalesce(json_extract(data,'$.blocker_notification.status'),'') != 'confirmed'
                """,(json.dumps(event['blocker_notification']),sequence,outcome.get('run'))).rowcount
        if not save():
            return
        try:
            if not self.delivery_allowed(sequence):
                raise Blocked('Request is paused after folder removal')
            identity=await app._send_generated('text',event['group_id'],event['message_id'],text,event.get('source_topic_id'),operation_key=event['blocker_notification']['operation_key'])
            event['blocker_notification'].update(status='confirmed',message_id=identity)
        except Exception as exc:
            event['blocker_notification'].update(status='blocked',reason=str(exc))
        save()

    async def reconcile_blockers(self):
        """Bounded recovery includes the gap before an outgoing row was created."""
        rows=self.app.db.execute("""
            SELECT sequence,data FROM trigger_requests
            WHERE status IN ('blocked','uncertain')
              AND json_extract(data,'$.outcome.blocker_report_id') IS NULL
              AND json_extract(data,'$.outcome.observed_running') IS NULL
              AND json_extract(data,'$.outcome.sign_in') IS NULL
              AND json_extract(data,'$.outcome.status') IN ('blocked','project_choice')
              AND COALESCE(json_extract(data,'$.blocker_notification.status'),'')!='confirmed'
            ORDER BY sequence LIMIT 10
        """).fetchall()
        for sequence,data in rows:
            await self.notify_blocker(sequence,json.loads(data))

    def cancel_pending(self, sequence, initiated_by=None):
        """Withdraw a queued request and release its exact captured run together."""
        with self.app.db as db:
            row = db.execute("""
                UPDATE trigger_requests SET status='cancelled'
                WHERE sequence=? AND status='pending'
                    AND (? IS NULL OR COALESCE(json_extract(data, '$.outcome.initiated_by'), message_id)=?)
                RETURNING data
            """, (sequence, initiated_by, initiated_by)).fetchone()
            if not row:
                return False
            request = json.loads(row[0])
            if request.get('task_id'):
                task = self.app._task(request['task_id'])
                if (task.get('phase') == 'waiting_for_chat' and task.get('status') == 'busy'
                        and task['message_id'] == request['message_id']
                        and task['run'] == request.get('outcome', {}).get('run')):
                    task.update(status='cancelled', reason='Withdrawn before Codex submission')
                    request['outcome'] = task
                    db.execute('UPDATE tasks SET data=? WHERE id=?', (json.dumps(task), task['task_id']))
                    db.execute('UPDATE trigger_requests SET data=? WHERE sequence=?',
                               (json.dumps(request), sequence))
            return True

    async def read_trigger(self, group, message, expected_topic):
        try:
            trigger=await self.app._read(group,message)
        except MissingMessage:
            return None
        if not MARKER.search(trigger.text):
            return None
        if expected_topic is not None and trigger.topic_id!=expected_topic:
            raise Blocked('Telegram request moved to a different topic')
        return trigger

    async def dispatch(self):
        app=self.app
        await self.reconcile_blockers()
        waiting = None
        if self.recovery_due:
            from .recovery import Recovery
            self.recovery_due=False
            recovered=await Recovery(app).recover()
            if recovered.get('service'):
                self.recovery_due = True
                return dict(recovered, status='pending')
            for task in recovered['tasks']:
                if task.get('status')!='blocked': continue
                if task.get('phase') in ('creating_chat','executing') and task.get('owner_guidance'):
                    waiting = {'status':'blocked','task_id':task['task_id'],'reason':task['owner_guidance']}
        from .retry import dispatch_retry
        retry = await dispatch_retry(app)
        if retry is not None:
            return retry
        rows = app.db.execute("SELECT sequence,group_id,message_id,data FROM trigger_requests WHERE status='pending' ORDER BY sequence").fetchall()
        for row in rows:
            try:
                result = await self.dispatch_one(row)
            except Unresolved as error:
                waiting = waiting or dict(status='blocked', reason=str(error))
                continue
            except Occupied as error:
                result = dict(status='busy', reason=str(error))
            # A request-local failure leaves this chat in order. Authorization
            # and service-wide pauses still stop the entire dispatch pass.
            if result.get('service') or result.get('status') not in ('busy', 'pending'):
                return result
            waiting = waiting or result
        if waiting:
            return waiting
        if self.requires_recovery():
            return dict(status='blocked', reason='Previous task requires recovery')
        return dict(status='idle')

    async def dispatch_one(self, row):
        app = self.app
        sequence,group,message,data=row
        event=json.loads(data)
        try:
            await check_telegram(app)
            trigger=await self.read_trigger(group,message,event.get('source_topic_id',event.get('topic_id')))
        except TELEGRAM_ERRORS:
            raise
        except TELEGRAM_TRANSIENT:
            return {'status':'pending','reason':'Telegram read unavailable. Retrying the original request.'}
        except Exception as error:
            event['outcome']={'status':'blocked','reason':str(error)}
            with app.db:
                if not app.db.execute("UPDATE trigger_requests SET status='blocked',data=? WHERE sequence=? AND status='pending' AND data=?",(json.dumps(event),sequence,data)).rowcount:
                    return dict(status='busy')
            await self.notify_blocker(sequence,event)
            return event['outcome']
        if trigger is None or not app.worktrees.allows_message(group,trigger.topic_id,message):
            self.cancel_pending(sequence)
            return {'status':'cancelled'}
        pause = await check_codex(app)
        if pause: return pause
        event['source_topic_id']=trigger.topic_id
        binding = app.db.execute('SELECT task_id FROM topic_tasks WHERE group_id=? AND topic_id=?',
                                 (group,trigger.topic_id)).fetchone()
        if binding:
            owner = app._task(binding[0])
        else:
            task_id = uuid.uuid4().hex
            owner = dict(task_id=task_id, group_id=group, topic_id=trigger.topic_id, folder=str(app.workspace/task_id))
            try:
                project = await app._project(group)
                if project.get('project_id'):
                    owner.update(await app.worktrees.route(group,trigger.topic_id,project))
            except TELEGRAM_TRANSIENT:
                return dict(status='pending', reason='Project lookup unavailable. Retrying the original request.')
            except (*TELEGRAM_ERRORS, CodexAuthorizationRequired):
                raise
            except Exception:
                pass  # The normal route check supplies the user-facing blocker.
        async with app.claims.hold(owner, sequence):
            return await self.run_claimed(sequence, group, message, event, trigger, owner, data)

    async def run_claimed(self, sequence, group, message, event, trigger, owner, original):
        app = self.app
        with app.db:
            claimed=app.db.execute("UPDATE trigger_requests SET status='running',data=? WHERE sequence=? AND status='pending' AND data=?",(json.dumps(event),sequence,original)).rowcount
        if not claimed: return {'status':'busy'}
        await app.progress.refresh()
        try:
            if event.get('task_id'):
                from .recovery import Recovery
                task = app._task(event['task_id'])
                if (task.get('phase') != 'waiting_for_chat' or task.get('status') != 'busy'
                        or (task['group_id'],task['message_id'],task['topic_id']) != (group,message,trigger.topic_id)):
                    raise Blocked('Waiting request no longer matches the original task')
                task.update(phase='captured', status='running')
                app._save(task)
                outcome = await Recovery(app).one(task)
                if outcome['status'] == 'pending':
                    # No external start. Recovery still owns this captured run.
                    return outcome
            else:
                outcome=await app._handle(dict(action='task',group_id=group,message_id=message,scope='topic',destination='project',context_upper_bound=message,request_sequence=sequence,source_topic_id=trigger.topic_id), owned=owner)
        except CodexAuthorizationRequired:
            raise
        except (*TELEGRAM_TRANSIENT, *TELEGRAM_ERRORS) as error:
            # Only an unbound claim precedes every external task effect.
            with app.db:
                released=app.db.execute(
                    "UPDATE trigger_requests SET status='pending' WHERE sequence=? AND status='running' AND json_extract(data,'$.task_id') IS NULL",
                    (sequence,)).rowcount
            if isinstance(error, TELEGRAM_ERRORS):
                raise
            if released:
                return {'status':'pending','reason':'Telegram read unavailable. Retrying the original request.'}
            outcome={'status':'blocked','reason':str(error)}
        except Exception as error:
            outcome={'status':'blocked','reason':str(error)}
        event=json.loads(app.db.execute('SELECT data FROM trigger_requests WHERE sequence=?',(sequence,)).fetchone()[0])
        event['outcome']=outcome
        status=outcome["status"] if outcome.get("status") in ("finished","cancelled") else "blocked"
        if outcome.get('status') == 'busy':
            status = 'pending'
            app.claims.remember_waiter(event,owner['task_id'])
        if event.get('task_id'):
            task=app._task(event['task_id'])
            if task.get('status')=='blocked' and task.get('phase') in ('creating_chat','executing'):
                status='uncertain'
        with app.db:
            app.db.execute("UPDATE trigger_requests SET status=CASE WHEN status='paused' THEN 'paused' ELSE ? END,data=? WHERE sequence=?",(status,json.dumps(event),sequence))
        if status in ('blocked', 'uncertain') and not outcome.get('blocker_report_id') and not outcome.get('sign_in'):
            await self.notify_blocker(sequence,event)
        return outcome

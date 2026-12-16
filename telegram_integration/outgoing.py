"""Durable Telegram send identities; no guessing from matching message text."""
import inspect
import json
import secrets
import uuid
from pathlib import Path
from .attachments import digest
from .contracts import Blocked, FrozenDocument, fits_telegram

class Outgoing:
    def __init__(self, app):
        self.app=app
        app.db.execute('CREATE TABLE IF NOT EXISTS outgoing_operations (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        # Recover which generated messages are task results from the existing
        # journal, including deliveries confirmed before context filtering.
        app.db.execute("""
            CREATE INDEX IF NOT EXISTS delivered_results ON outgoing_operations(
                json_extract(data,'$.group_id'), CAST(json_extract(data,'$.message_id') AS INTEGER)
            ) WHERE id GLOB 'task:*:run:*'
        """)
        # A later turn in the same topic reuses the task row. Keep the
        # revocation tied to each send even when that task advances.
        app.db.execute("""
            CREATE TEMP VIEW admission_holds AS
            SELECT send.group_id FROM generated_sends AS send
            LEFT JOIN outgoing_operations AS op ON op.id=send.id
            WHERE send.status!='confirmed' AND NOT (
                json_extract(op.data,'$.kind') IS 'document'
                AND json_extract(op.data,'$.revoked') IS 1
            )
        """)
        # Old uncertain rows have no payload/random ID and must continue blocking.
        if hasattr(app.telegram,'set_outgoing_observer'):
            app.telegram.set_outgoing_observer(self.acknowledge)

    def revoke_task_sends(self, group):
        """Keep unacknowledged sends for manual recovery, never automatic retry."""
        self.app.db.execute("""
            UPDATE outgoing_operations SET data=json_set(data,'$.revoked',1)
            WHERE id IN (SELECT id FROM generated_sends
                         WHERE group_id=? AND status!='confirmed' AND id GLOB 'task:*:run:*')
        """, (group,))

    def is_result(self, group, message):
        return self.app.db.execute("""
            SELECT 1 FROM outgoing_operations WHERE id GLOB 'task:*:run:*'
            AND json_extract(data,'$.group_id')=?
            AND CAST(json_extract(data,'$.message_id') AS INTEGER)=?
        """, (group, message)).fetchone() is not None

    def possible_echo(self, group, text):
        """Unconfirmed legacy sends have no recorded payload to rule out."""
        return self.app.db.execute("""
            SELECT 1 FROM generated_sends AS send
            LEFT JOIN outgoing_operations AS op ON op.id=send.id
            WHERE send.group_id=? AND send.status!='confirmed'
            AND (op.id IS NULL OR json_extract(op.data,'$.args[1]')=?) LIMIT 1
        """, (group, text)).fetchone() is not None

    def acknowledge(self, random_id, message_id):
        if self.app.progress.acknowledge(random_id, message_id):
            return True
        app=self.app
        for identity,data in app.db.execute('SELECT id,data FROM outgoing_operations').fetchall():
            operation=json.loads(data)
            if operation['random_id']==random_id:
                operation['message_id']=str(message_id)
                with app.db:
                    app.db.execute('UPDATE outgoing_operations SET data=? WHERE id=?',(json.dumps(operation),identity))
                    app.db.execute('INSERT OR IGNORE INTO generated_messages VALUES (?,?)',(operation['group_id'],int(message_id)))
                    app.db.execute("UPDATE generated_sends SET status='confirmed' WHERE id=?",(identity,))
                return True
        return False

    async def send(self, kind, group, args, key=None, *, document_sha256=None):
        app=self.app
        start_epoch = app.folder_access.state(group)[0]
        identity=key or uuid.uuid4().hex
        row=app.db.execute('SELECT data FROM outgoing_operations WHERE id=?',(identity,)).fetchone()
        if row:
            operation=json.loads(row[0])
            if operation.get('message_id') is not None:
                return operation['message_id']
            if not operation['replayable']:
                raise Blocked('Telegram outcome cannot be reconciled: adapter has no stable send identity; inspect Telegram manually')
        else:
            if app.db.execute("SELECT 1 FROM generated_sends WHERE group_id=? AND status!='confirmed' AND id NOT IN (SELECT id FROM outgoing_operations)",(group,)).fetchone():
                raise Blocked('Legacy Telegram send lacks a durable identity; inspect Telegram before new delivery')
            method=app.telegram.create_reference if kind=='reference' else getattr(app.telegram,'send_'+kind)
            replayable='random_id' in inspect.signature(method).parameters
            stored=list(args)
            if kind in ("text", "reference") and not fits_telegram(stored[1]):
                raise Blocked("Text exceeds Telegram message limit")
            if kind=='document':
                stored[1]=str(Path(stored[1]).absolute())
            original_sha256=(document_sha256 or digest(stored[1])) if kind=='document' else None
            operation=dict(kind=kind,group_id=group,args=stored,random_id=secrets.randbits(63),replayable=replayable,account_id=await app.telegram.self_id() if hasattr(app.telegram,'self_id') else None)
            if kind=='document': operation['sha256']=original_sha256
            if identity.startswith(('command:', 'routing:', 'control:', 'interrupt:')):
                operation['epoch'] = app.folder_access.state(group)[0]
        group=operation['group_id']; args=list(operation['args']); kind=operation['kind']
        if app.control.is_group(group) or identity.startswith('control:'):
            await app.control.require_access(group)
        else:
            await app._access(group)
        if operation.get('account_id') is not None and await app.telegram.self_id()!=operation['account_id']:
            raise Blocked('Outgoing operation belongs to a different Telegram account')
        if kind=='document':
            args[1]=Path(args[1])
            if (document_sha256 is not None and operation.get('sha256')!=document_sha256
                    or args[1].is_symlink() or digest(args[1])!=operation['sha256']):
                raise Blocked('Pending Telegram upload changed; original payload is required')
        owner=identity.split(':')
        if len(owner)>2 and owner[0]=='request' and not app.monitoring.delivery_allowed(int(owner[1])):
            raise Blocked('Source request is paused after folder removal')
        method=app.telegram.create_reference if kind=='reference' else getattr(app.telegram,'send_'+kind)
        send_args=list(args)
        if kind=='document':
            send_args[1]=FrozenDocument.capture(args[1],operation['sha256'])
        if identity.startswith('task:'):
            app._check_epoch(group, start_epoch)
        if 'epoch' in operation and operation['epoch'] != app.folder_access.state(group)[0]:
            raise Blocked('Telegram access changed before operation could be confirmed.')
        if not row:
            with app.db:
                app.db.execute('INSERT INTO outgoing_operations VALUES (?,?)',(identity,json.dumps(operation)))
                app.db.execute('INSERT INTO generated_sends VALUES (?,?,?)',(identity,group,'pending'))
        try:
            message=await method(group,*send_args,**({'random_id':operation['random_id']} if operation['replayable'] else {}))
        except BaseException:
            with app.db:
                app.db.execute("UPDATE generated_sends SET status='uncertain' WHERE id=? AND status!='confirmed'",(identity,))
            raise
        self.acknowledge(operation['random_id'],message)
        if kind=='document' and (args[1].is_symlink() or digest(args[1])!=operation['sha256']):
            raise Blocked('Telegram upload changed during delivery; original payload is required')
        return str(message)

    async def reconcile(self, *, controls_only=False):
        app=self.app
        outcomes=[]
        for identity,data in app.db.execute("SELECT outgoing_operations.id,data FROM outgoing_operations JOIN generated_sends USING(id) WHERE status!='confirmed'").fetchall():
            operation=json.loads(data)
            owner=identity.split(':')
            if controls_only and owner[0] not in ('command', 'routing', 'control', 'interrupt'):
                continue
            if len(owner)>2 and owner[0]=='request' and not app.monitoring.delivery_allowed(int(owner[1])):
                outcomes.append({'operation_id':identity,'status':'paused','reason':'Source request is paused after folder removal'})
                continue
            if len(owner)>2 and owner[0]=='task':
                try:
                    task=app._task(owner[1])
                except Blocked:
                    outcomes.append({'operation_id':identity,'status':'blocked','reason':'Task owner is unavailable; inspect before replaying'})
                    continue
                if (operation.get('revoked') or task.get('status')=='paused'
                        or not identity.startswith(f"task:{owner[1]}:run:{task.get('run')}:")):
                    outcomes.append({'operation_id':identity,'status':'paused','reason':'Paused task requires explicit known-result delivery after readiness'})
                    continue
            try:
                await self.send(operation['kind'],operation['group_id'],operation['args'],identity)
                outcomes.append({'operation_id':identity,'status':'confirmed'})
            except Exception as exc:
                outcomes.append({'operation_id':identity,'status':'blocked','reason':str(exc)})
        for identity, in app.db.execute("SELECT id FROM generated_sends WHERE status!='confirmed' AND id NOT IN (SELECT id FROM outgoing_operations)"):
            outcomes.append({'operation_id':identity,'status':'blocked','reason':'Legacy send lacks durable payload and random identity; inspect Telegram manually'})
        return {'status':'blocked' if any(x['status']=='blocked' for x in outcomes) else 'paused' if any(x['status']=='paused' for x in outcomes) else 'reconciled','operations':outcomes}

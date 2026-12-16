"""Owner-authorized retry of one frozen attempt, under dispatch ownership."""
import json
from pathlib import Path

from .authorization import CodexAuthorizationRequired, check_codex, check_telegram
from .contracts import Blocked, attempt_identity
from .recovery import Recovery
from .checkouts import VerifiedDestination
from .claims import Occupied, Unresolved


async def retry_candidates(app, source):
    rows = app.db.execute("""
        SELECT sequence, data FROM trigger_requests
        WHERE group_id=? AND message_id<? AND status IN ('blocked','uncertain')
        ORDER BY sequence
    """, (source.group_id, source.message_id))
    targets = []
    for sequence, data in rows:
        event = json.loads(data)
        outcome = event.get('outcome', {})
        if not event.get('task_id') or outcome.get('topic_id') != source.topic_id:
            continue
        task = app._task(event['task_id'])
        if (task.get('initiated_by', 0) >= source.message_id
                or task.get('status') != 'blocked' or task['run'] != outcome.get('run')
                or task['message_id'] != event['message_id']):
            continue
        uncertain = task.get('phase') == 'executing'
        label = f"Request {task['message_id']}, attempt {task['run']}"
        if uncertain:
            label += ' — Check the original chat first. Retrying an uncertain turn can duplicate work.'
        targets.append(dict(attempt_identity(task), sequence=sequence, label=label, confirm=uncertain))
    return targets


def matches(task, target):
    return task['status'] == 'blocked' and all(
        value == target.get(key) for key, value in attempt_identity(task).items()
    )


async def retry(app, target):
    task = app._task(target['task_id'])
    if not matches(task, target):
        return 'This attempt has changed. Check #status.'
    await app._task_access(task)
    with app.db:
        queued = app.db.execute("""
            UPDATE trigger_requests SET data=json_set(data,'$.retry_target',json(?))
            WHERE sequence=? AND status IN ('blocked','uncertain')
              AND json_extract(data,'$.outcome.run')=?
              AND json_extract(data,'$.retry_target') IS NULL
        """, (json.dumps(target), target['sequence'], target['run'])).rowcount
    return 'Retry queued for verification.' if queued else 'Retry already queued or attempt changed.'


def new_attempt(task):
    folder = Path(task['folder'])
    run = task['run'] + 1
    snapshot = {}
    for stem, suffix in (('input', 'txt'), ('context', 'json'), ('inputs', 'json')):
        old = f"{stem}-{task['run']}.{suffix}"
        new = f'{stem}-{run}.{suffix}'
        content = (folder/old).read_bytes()
        destination = folder/new
        if not destination.exists():
            with destination.open('xb') as stream:
                stream.write(content)
        snapshot[new] = task['snapshot_sha256'][old]
    saved = ('task_id', 'group_id', 'topic_id', 'message_id', 'scope', 'folder',
             'chat_id', 'membership', 'access_epoch', 'inputs', 'reference_sync')
    destination = VerifiedDestination.from_record(task).as_record() if task.get('project_id') else {}
    return dict({key: task[key] for key in saved if key in task}, **destination,
                status='running', run=run, phase='captured', snapshot_sha256=snapshot)


def clear_retry(app, sequence):
    with app.db:
        app.db.execute("UPDATE trigger_requests SET data=json_remove(data,'$.retry_target') WHERE sequence=?",
                       (sequence,))


async def refuse(app, sequence, task, reason):
    clear_retry(app, sequence)
    await app._task_access(task)
    await app._send_generated('text', task['group_id'], task['message_id'], reason, task['topic_id'])
    return {'status': 'blocked', 'reason': reason}


async def dispatch_retry(app):
    rows = app.db.execute("""
        SELECT sequence, data FROM trigger_requests WHERE status IN ('blocked','uncertain')
        AND json_extract(data,'$.retry_target') IS NOT NULL ORDER BY sequence
    """).fetchall()
    for row in rows:
        task = app._task(json.loads(row[1])['retry_target']['task_id'])
        try:
            async with app.claims.hold(task, row[0], resume=True):
                if app.db.execute('SELECT 1 FROM trigger_requests WHERE sequence=? AND data=?', row).fetchone():
                    return await run_retry(app, row)
        except (Occupied, Unresolved):
            continue


async def run_retry(app, row):
    await check_telegram(app)
    pause = await check_codex(app)
    if pause:
        return pause
    sequence, data = row
    event = json.loads(data)
    target = event.pop('retry_target')
    task = app._task(target['task_id'])
    if not matches(task, target):
        return await refuse(app, sequence, event['outcome'], 'The original attempt changed. No retry started.')
    recovery = Recovery(app)
    await app._task_access(task)
    if task['phase'] == 'capturing_inputs':
        return await refuse(app, sequence, task, 'Original inputs are incomplete. Send a fresh #codex request.')
    try:
        if not task.get('chat_id'):
            raise Blocked('Unknown chat')
        await recovery.validate_route(task)
    except CodexAuthorizationRequired:
        raise
    except Blocked:
        return await refuse(app, sequence, task, 'Verify the original project and chat before #retry.')
    try:
        recovery.snapshot(task)
        recovery.inputs(task)
    except (Blocked, OSError):
        return await refuse(app, sequence, task, 'Original inputs are missing or changed. Restore them before #retry.')
    # Known results and incomplete sends stay on the original run. Reconcile
    # a lost start against its exact correlation before considering a new turn.
    if task['phase'] not in ('terminal_failed', 'terminal_interrupted') and task.get('result_status') != 'blocked':
        task = await recovery.one(task)
        await app.monitoring.record_recovery_outcome(task)
        if task['phase'] == 'executing' and not (target['confirm'] and task.get('owner_guidance')):
            return await refuse(app, sequence, task, 'Original turn is running or could not be verified. No retry started.')
        if task['phase'] not in ('executing', 'terminal_failed', 'terminal_interrupted'):
            clear_retry(app, sequence)
            return task

    await app._task_access(task)
    try:
        trigger = await app.monitoring.read_trigger(task['group_id'], task['message_id'], task['topic_id'])
    except Blocked:
        return await refuse(app, sequence, task, 'Verify the original topic before #retry.')
    if trigger is None:
        return await refuse(app, sequence, task, 'Original request withdrawn. No retry started.')
    try:
        attempt = new_attempt(task)
        attempt['initiated_by'] = target.get('command_id', task['message_id'])
        recovery.snapshot(attempt)
        recovery.inputs(attempt)
    except (Blocked, OSError, KeyError):
        return await refuse(app, sequence, task, 'Retry inputs are unavailable or changed. Check the task folder.')
    event.pop('outcome')
    event.pop('blocker_notification', None)
    event.setdefault('attempts', []).append(task)
    with app.db:
        claimed = app.db.execute("""
            UPDATE trigger_requests SET status='running',data=?
            WHERE sequence=? AND status IN ('blocked','uncertain')
              AND json_extract(data,'$.retry_target.run')=?
        """, (json.dumps(event), sequence, target['run'])).rowcount
        if not claimed:
            return {'status': 'blocked', 'reason': 'Retry is no longer authorized.'}
        app._save(attempt)
    task = await recovery.one(attempt)
    await app.monitoring.record_recovery_outcome(task)
    return task

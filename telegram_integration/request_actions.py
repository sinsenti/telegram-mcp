"""Owner actions on exact requests, independent of the execution lock."""
from datetime import datetime, timedelta, timezone
import time

from . import interruption
from .commands import command_source
from .contracts import numbered_pages
from .retry import retry, retry_candidates


async def cancel_candidates(app, source):
    rows = app.db.execute("""
        SELECT sequence, message_id, status, json_extract(data, '$.task_id'),
               COALESCE(json_extract(data, '$.outcome.initiated_by'), message_id) FROM trigger_requests
        WHERE group_id=? AND message_id<? AND status IN ('pending','running','uncertain') ORDER BY sequence
    """, (source.group_id, source.message_id)).fetchall()
    targets = []
    for sequence, message, status, task_id, initiated_by in rows:
        if initiated_by >= source.message_id:
            continue
        if source.reply_to_id not in (None, source.topic_id, message):
            continue
        if status != 'pending':
            target = interruption.active_target(app, task_id)
            if target and (target.get('initiated_by') or 0) < source.message_id and (target['group_id'], target['topic_id'], target['message_id']) == (
                source.group_id, source.topic_id, message
            ):
                targets.append(dict(message_id=message, active=target, label=f'Request {message} (active)'))
            continue
        original = await app.monitoring.read_trigger(source.group_id, message, None)
        if original and original.topic_id == source.topic_id:
            targets.append(dict(sequence=sequence, message_id=message, status='pending', initiated_by=initiated_by))
    return targets


async def cancel(app, target):
    if 'active' in target:
        return await interruption.request(app, target['active'])
    if app.monitoring.cancel_pending(target['sequence'], target['initiated_by']):
        return f"Cancelled queued request {target['message_id']}."
    return f"Request {target['message_id']} is no longer queued. Nothing cancelled."


def fresh(event):
    try:
        created = datetime.fromisoformat(event["created_at"])
        return datetime.now(timezone.utc) - created <= timedelta(minutes=5)
    except (KeyError, TypeError, ValueError):
        return False


def claim(app, key):
    """A repeated event must never apply a second change, even if its reply failed."""
    with app.db:
        return app.db.execute("INSERT OR IGNORE INTO request_commands VALUES (?)", (key,)).rowcount


async def dispatch(app, event, command):
    group, message = int(event['group_id']), int(event['message_id'])
    key = f"command:{event['account_id']}:{group}:{message}"
    if app.db.execute('SELECT 1 FROM request_commands WHERE id=?', (key,)).fetchone():
        return {'status': 'duplicate'}
    source = await command_source(app, event)
    if source is None:
        return {'status': 'ignored'}
    prompts = app.monitoring.request_prompts
    selection = command is None
    if selection:
        for scope, pages in prompts.items():
            if scope[:2] == (group, source.topic_id) and source.reply_to_id in pages:
                prompt = source.reply_to_id
                expiry, targets, numbers = pages[prompt]
                break
        else:
            return None
        app.monitoring.remember_control(group, message)
        if expiry <= time.monotonic() or event["kind"] != 'new_message' or message <= prompt or not fresh(event):
            return {'status': 'ignored'}
        number = source.text.strip()
        if len(number) > 6 or int(number) not in numbers:
            return {'status': 'ignored'}
        command = scope[2]
        targets = [targets[int(number) - 1]]
    else:
        scope = group, source.topic_id, command
        candidates = retry_candidates if command == '#retry' else cancel_candidates
        targets = await candidates(app, source)
        if source.reply_to_id not in (None, source.topic_id):
            targets = [t for t in targets if t['message_id'] == source.reply_to_id]

    if not claim(app, key):
        return {'status': 'duplicate'}
    prompts.pop(scope, None)
    if not targets:
        text = f'No eligible request for {command} in this topic.'
    elif not selection and (len(targets) > 1 or not fresh(event) or targets[0].get('confirm')):
        heading = f"Reply with a number within ten minutes to confirm {command} for that request."
        labels = [t.get('label', f"Request {t['message_id']}") for t in targets]
        pages = {}
        for index, (text, numbers) in enumerate(numbered_pages(heading, labels)):
            prompt = await app._send_generated('text', group, message, text, source.topic_id,
                                               operation_key=key if index == 0 else f'{key}:{index}')
            pages[int(prompt)] = time.monotonic() + 600, targets, numbers
        prompts[scope] = pages
        return {'status': 'request_choice'}
    else:
        if command == '#retry':
            text = await retry(app, dict(targets[0], command_id=message))
        else:
            text = await cancel(app, targets[0])
    await app._send_generated('text', group, message, text, source.topic_id, operation_key=key)
    return {'status': 'answered'}

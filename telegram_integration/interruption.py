"""Owner cancellation of an exact listener execution."""
from pathlib import Path

from .contracts import InterruptRejected


def active_target(app, task_id):
    if not task_id:
        return None
    task = app._task(task_id)
    if task.get('phase') != 'executing' or task['status'] == 'paused':
        return None
    return {key: task.get(key) for key in (
        'task_id', 'run', 'group_id', 'topic_id', 'message_id', 'chat_id',
        'client_request_id', 'turn_id',
    )}


async def request(app, target):
    message = target['message_id']
    if active_target(app, target['task_id']) != target or not target['turn_id']:
        return f'Interruption rejected for request {message}. No matching active turn.'
    task = app._task(target['task_id'])
    if not task.get('cancel_request'):
        task['cancel_request'] = {'turn_id': task['turn_id'], 'status': 'requested'}
        app._save(task)
        try:
            await app.codex.interrupt_turn(task['chat_id'], Path(task['cwd']), task['turn_id'])
        except Exception as error:
            if active_target(app, target['task_id']) == target:
                task = app._task(task['task_id'])
                if isinstance(error, InterruptRejected):
                    task['cancel_request']['status'] = 'rejected'
                else:
                    task['cancel_request']['status'] = 'uncertain'
                app._save(task)
        if active_target(app, target['task_id']) != target:
            return f'Request {message} is no longer active. See the original request for its outcome.'
    if task['cancel_request']['status'] == 'rejected':
        return f'Interruption rejected for request {message}. No matching live turn accepted the request.'
    if task['cancel_request']['status'] == 'uncertain':
        return f'Interruption uncertain for request {message}. Inspect the original chat before retrying.'
    return f'Interruption requested for request {message}. Waiting for the turn outcome.'


async def stopped(app, task, turn_id):
    app._save(task)  # Incorporate any cancellation made while run() was awaiting events.
    if not turn_id or turn_id != task.get('turn_id'):
        task.update(status='blocked', reason='Unexpected turn identity. Inspect the original chat.')
    elif task.get('cancel_request', {}).get('turn_id') == turn_id:
        task['cancel_request']['status'] = 'confirmed'
        task.update(status='cancelled', phase='terminal_interrupted', reason='Interruption confirmed')
    else:
        task.update(status='blocked', phase='terminal_interrupted', reason='Codex turn interrupted')
    app._save(task)
    await report(app, task)


async def report(app, task):
    cancel = task.get('cancel_request')
    if not cancel or cancel['turn_id'] != task.get('turn_id') or cancel.get('report_id'):
        return
    if task['status'] == 'cancelled':
        status = 'confirmed'
        text = 'Interruption confirmed. Any partial changes have been preserved.'
    elif task.get('phase') in ('terminal_result', 'reporting', 'complete'):
        status = 'rejected'
        text = 'The turn completed before interruption.'
    elif task.get('phase') == 'terminal_failed':
        status = 'rejected'
        text = 'The turn failed before interruption. Inspect the original chat.'
    else:
        return
    cancel['status'] = status
    app._save(task)
    try:
        await app._task_access(task)
        cancel['report_id'] = await app._send_generated(
            'text', task['group_id'], task['message_id'], text, task['topic_id'],
            operation_key=f"interrupt:{task['client_request_id']}:{status}",
        )
        cancel.pop('report_blocker', None)
    except Exception:
        cancel['report_blocker'] = 'Interruption outcome could not be delivered.'
    app._save(task)

"""Operational commands from eligible Telegram observations."""

import time

from .contracts import MissingMessage
from .health import read_health
from .authorization import sign_in_required

REVIEWS = {'#approve', '#reject', '#permission'}
READ_ONLY = {'#help', '#status', '#queue', '#health'}
REQUEST_ACTIONS = {'#cancel', '#retry'}

CONTROL_HELP = """#help — Show Codex Control commands.
#health — Check listener and service health.
#approve <id> or #reject <id> — Send a new message while Codex is waiting for this decision.
#queue all — List outstanding requests across projects."""

HELP = """#help — Show these examples.
#health — Check listener and service health.
#status — Show work in this topic.
#queue — List outstanding requests in this group.
#codex Write a greeting — Queue work in this topic.
#project — Show or select this group’s Codex project.
#retry — Reply to a failed request to retry its saved inputs or finish delivery.
#cancel — Withdraw queued work or request interruption of an active turn. Reply to a request to target it.
#worktree new voice-messages — Propose an Orca checkout in a fresh topic.
#link — Choose an existing Codex chat for this topic."""


def command_name(text):
    """Match the first whole token, leaving mentions and ordinary hashtags alone."""
    token = text.split(maxsplit=1)
    if token and token[0].lower() in REVIEWS | READ_ONLY | REQUEST_ACTIONS | {'#link', '#project', '#worktree'}:
        return token[0].lower()
    return None


def queue_report(app, group, topic=None):
    scoped = """
        SELECT group_id, COALESCE(json_extract(data, '$.source_topic_id'),
                                  json_extract(data, '$.topic_id'), 1) AS topic,
               message_id, status, json_extract(data, '$.outcome.phase')
        FROM trigger_requests
        WHERE (? IS NULL OR group_id=?) AND (? IS NULL OR topic=?)
    """
    params = (group, group, topic, topic)
    rows = app.db.execute(scoped + """
        AND status IN ('pending','running','blocked','paused','uncertain')
        ORDER BY sequence LIMIT 31
    """, params).fetchall()
    if not rows and topic:
        last = app.db.execute(scoped + """
            AND status IN ('finished','cancelled') ORDER BY sequence DESC LIMIT 1
        """, params).fetchone()
        if last:
            return f'Last request · Message {last[2]} · {last[3]}'
    if not rows:
        if group is None:
            return 'No requests outstanding across projects.'
        return 'No requests outstanding in this topic.' if topic else 'No requests outstanding in this group.'
    lines = ['Topic status' if topic else 'Group queue']
    if group is None:
        lines = ['All project queues']
    for index, (project, thread, message, status, phase) in enumerate(rows[:30], 1):
        if status == 'pending' and phase == 'waiting_for_chat':
            status = 'waiting for chat'
        prefix = '' if topic else f'Topic {thread} · '
        if group is None:
            prefix = f'Group {project} · {prefix}'
        lines.append(f'{index}. {prefix}Message {message} · {status}')
    if len(rows) > 30:
        lines.append('Showing the first 30 requests.')
    return '\n'.join(lines)


def health_report(app):
    now = time.time()
    report = read_health(app.execution_path.parent, now=now)

    def state(key, *allowed):
        value = report[key]
        return value.replace('_', ' ') if value in allowed else 'unknown'

    worker = ('active', 'stalled', 'active_turn', 'exited', 'stopped')
    sync = report['last_sync']
    age = f'{int((now-sync)//60)} min ago' if type(sync) in (float, int) and 0 <= sync <= now else 'unknown'
    blockers = report['recovery_blockers']
    count = sum(blockers.values()) if isinstance(blockers, dict) else 'unknown'
    return (
        f"Listener {report['listener']} · snapshot {report['snapshot']}\n"
        f"Telegram {state('connection', 'connected', 'disconnected')} · "
        f"{state('authorization', 'authorized', 'unauthorized')}\n"
        f"Dispatch {state('dispatch', *worker)} · Refresh {state('refresh', *worker)}\n"
        f"Codex {state('codex', 'installed', 'unavailable', 'active')}\n"
        f"Last sync {age} · Recovery blockers {count}"
        + "".join("\n" + text for text in sign_in_required(app.db).values())
    )


async def command_source(app, event):
    try:
        source = await app._read(int(event['group_id']), int(event['message_id']))
    except MissingMessage:
        return None
    return source if source.text == event['text'] else None


async def dispatch(app, event):
    group, message = int(event['group_id']), int(event['message_id'])
    source = await command_source(app, event)
    if source is None:
        return {'status': 'ignored'}
    key = f"command:{event['account_id']}:{group}:{message}"
    global_queue = source.text.lower().split() == ['#queue', 'all']
    control = app.control.is_group(group)
    command = command_name(source.text)
    if command == '#health':
        text = health_report(app)
    elif control:
        text = queue_report(app, None) if global_queue else CONTROL_HELP
    elif global_queue:
        text = 'Use #queue all in private Codex Control only.'
    elif command == '#status':
        text = queue_report(app, group, source.topic_id or 1)
    elif command == '#queue':
        text = queue_report(app, group)
    else:
        text = HELP
    if control:
        await app.control.send(text, operation_key=key, message_id=message, topic_id=source.topic_id)
    else:
        await app._send_generated('text', group, message, text, source.topic_id, operation_key=key)
    return {'status': 'answered'}

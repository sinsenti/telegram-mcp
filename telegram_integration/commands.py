"""Operational commands from eligible Telegram observations."""

from .contracts import MissingMessage

READ_ONLY = {'#help'}
REQUEST_ACTIONS = {'#cancel', '#retry'}

CONTROL_HELP = "#help — Show Codex Control commands."

HELP = """#help — Show these examples.
#codex Write a greeting — Queue work in this topic.
#retry — Reply to a failed request to retry its saved inputs or finish delivery.
#cancel — Cancel a queued request here, or reply to a request with #cancel.
#link — Choose an existing Codex chat for this topic."""


def command_name(text):
    """Match the first whole token, leaving mentions and ordinary hashtags alone."""
    token = text.split(maxsplit=1)
    if token and token[0].lower() in READ_ONLY | REQUEST_ACTIONS | {'#link'}:
        return token[0].lower()
    return None


async def dispatch(app, event):
    group, message = int(event['group_id']), int(event['message_id'])
    try:
        source = await app._read(group, message)
    except MissingMessage:
        return {'status': 'ignored', 'reason': 'Command deleted'}
    if source.text != event['text']:
        return {'status': 'ignored', 'reason': 'Command changed since observation'}
    key = f"command:{event['account_id']}:{group}:{message}"
    if app.control.is_group(group):
        await app.control.send(CONTROL_HELP, operation_key=key, message_id=message, topic_id=source.topic_id)
    else:
        await app._send_generated('text', group, message, HELP, source.topic_id, operation_key=key)
    return {'status': 'answered'}

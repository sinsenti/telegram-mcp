"""Operational commands from eligible Telegram observations."""

from .contracts import MissingMessage

READ_ONLY = {'#help'}

HELP = """#help — Show these examples.
#codex Write a greeting — Queue work in this topic.
#project — Show or select this group’s Codex project.
#link — Choose an existing Codex chat for this topic."""


def command_name(text):
    """Match the first whole token, leaving mentions and ordinary hashtags alone."""
    token = text.split(maxsplit=1)
    if token and token[0].lower() in READ_ONLY | {'#link', '#project'}:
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
    await app._send_generated('text', group, message, HELP, source.topic_id,
                              operation_key=f"command:{event['account_id']}:{group}:{message}")
    return {'status': 'answered'}

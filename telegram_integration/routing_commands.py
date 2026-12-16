"""Owner routing controls after monitoring admission."""
import re
from collections import Counter
from dataclasses import dataclass
from time import monotonic


def display(value, fallback):
    if re.search(r"[/\\]|\b(?:token|secret|password|api[_-]?key|bearer)\b|\S{40,}", value, re.I):
        return fallback
    return ' '.join(value.split())[:100] or fallback


def choices_text(choices, noun, label):
    names = [display(item[label], noun.title()) for item in choices]
    counts = Counter(names)
    lines = [f'Reply directly with a {noun} number within 10 minutes:']
    for item, name in zip(choices, names):
        if counts[name] > 1:
            name += ' · ' + display(item[f'{noun}_id'][-8:], 'ID hidden')
        lines.append(f"{item['choice']}. {name}")
    return '\n'.join(lines)


@dataclass(frozen=True)
class Prompt:
    message: int
    choice_id: str
    count: int
    action: str
    deadline: float
    epoch: int


class RoutingCommands:
    def __init__(self, app):
        self.app = app
        self.prompts = {}

    def clear(self):
        self.prompts.clear()

    async def handle(self, event):
        app = self.app
        group, message = int(event['group_id']), int(event['message_id'])
        key = f'routing:{group}:{message}'
        if app.db.execute('SELECT 1 FROM generated_sends WHERE id=?', (key,)).fetchone():
            return {'status': 'duplicate'}
        source = await app._read(group, message)
        if source.text != event['text']:
            return {'status': 'ignored'}
        scope = group, source.topic_id
        token = source.text.strip().lower()
        command = dict(group_id=group, topic_id=source.topic_id)
        if token in ('#project', '#link'):
            command['action'] = token[1:]
        else:
            prompt = self.prompts.get(scope)
            if event['kind'] != 'new_message':
                return {'status': 'ignored'}
            if (not prompt or source.reply_to_id != prompt.message or not token.isascii()
                    or not token.isdecimal() or len(token) > 9 or not 1 <= int(token) <= prompt.count):
                return {'status': 'ignored'}
            app.monitoring.remember_control(group, message)
            if monotonic() >= prompt.deadline or prompt.epoch != app.folder_access.state(group)[0]:
                self.prompts.pop(scope)
                return {'status': 'ignored'}
            command.update(action=prompt.action, choice_id=prompt.choice_id, choice=int(token))
        if command['action'] == 'project':
            command['describe'] = True
        self.prompts.pop(scope, None)
        if command['action'] == 'link' and source.topic_id is None:
            outcome = {'status': 'blocked', 'reason': 'Send #link inside a Telegram topic.'}
            await app._send_generated('text', group, message, outcome['reason'], None, operation_key=key)
            return outcome
        outcome = await app._command(command)
        if outcome['status'] == 'busy' and token == '#project':
            # Catalog reads use a separate connection. Leave the running turn
            # and its exclusive adapter alone, including its project binding.
            outcome = await app._project(group, inspect_only=True)
        status = outcome['status']
        if status == 'assigned':
            text = f"Codex project: {display(outcome['name'], 'Assigned')}"
        elif status == 'linked':
            text = 'Linked this topic to its selected Codex chat.'
        elif status in ('project_choice', 'chat_choice'):
            noun, label = ('project', 'name') if status == 'project_choice' else ('chat', 'title')
            if outcome['choices']:
                text = choices_text(outcome['choices'], noun, label)
            else:
                text = f'No eligible Codex {noun}s are available.'
        elif status == 'busy':
            text = f"Execution is active. Send #{command['action']} again when it finishes."
        else:
            text = f"Destination unavailable or changed. Check the current binding and send #{command['action']} again."
        sent = await app._send_generated('text', group, message, text, source.topic_id,
                                         operation_key=key)
        if status in ('project_choice', 'chat_choice') and outcome['choices']:
            self.prompts[scope] = Prompt(int(sent), outcome['choice_id'], len(outcome['choices']),
                                         'project' if status == 'project_choice' else 'link',
                                         monotonic() + 600, app.folder_access.state(group)[0])
        return outcome

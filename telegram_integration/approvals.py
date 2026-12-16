"""Ephemeral one-command reviews for a live Codex turn."""

import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from .authorization import setting
from .contracts import Blocked, fits_telegram
from .review_display import TOKEN_BYTES, TOKEN_PATTERN, displayable


_FIELDS = {'threadId', 'turnId', 'itemId', 'startedAtMs', 'kind', 'command', 'cwd', 'reason',
           'commandActions', 'availableDecisions', 'proposedExecpolicyAmendment', 'environmentId'}
_NULL_ONLY = {'approvalId', 'additionalPermissions', 'networkApprovalContext',
              'proposedNetworkPolicyAmendments'}


def supported(params, cwd):
    choices = params.get('availableDecisions')
    if (params.keys() - _FIELDS - _NULL_ONLY or any(params.get(k) is not None for k in _NULL_ONLY)
            or params.get('kind', 'command') != 'command'
            or params.get('environmentId') not in (None, 'local')
            or type(params.get('startedAtMs')) is not int
            or not all(isinstance(params.get(k), str) and params[k] for k in ('threadId','turnId','itemId','command'))
            or choices is not None and (not isinstance(choices, list) or 'accept' not in choices
                                        or 'decline' not in choices and 'cancel' not in choices)
            or not displayable(params['command'], command=True)
            or not displayable(cwd) or not displayable(params.get('cwd'))
            or not Path(params['cwd']).is_absolute()):
        return False
    return True


def review_text(params, project, cwd, token):
    if not supported(params, cwd) or not displayable(project):
        return None
    directory = params['cwd']
    root = f"Project root: {cwd}\n" if directory != cwd else ""
    command = params['command']
    separator = '\n' if '\n' in command else ' '
    text = (f"#permission\nProject: {project}\n{root}Directory: {directory}\nCommand:{separator}{command}\n"
            f"One command only. Valid while Codex is waiting for this decision.\n#approve {token}\n#reject {token}")
    return text if fits_telegram(text) else None


@dataclass
class PendingReview:
    group: int
    owner: int
    future: asyncio.Future
    prompt_id: int = 0
    decision_id: int | None = None
    invalid: bool = False

    def invalidate(self):
        self.invalid = True
        if not self.future.done():
            self.future.set_result(None)


class Reviews:
    def __init__(self, app):
        self.app = app
        self.pending = {}
        self.generation = 0

    def invalidate(self):
        self.generation += 1
        for pending in self.pending.values():
            pending.invalidate()

    def edited(self, group, message_id):
        for pending in self.pending.values():
            if pending.group == group and message_id in (pending.prompt_id, pending.decision_id):
                pending.invalidate()

    async def review(self, task, project, params):
        app = self.app
        group = app.control.status()['group_id']
        owner = app.monitoring.ready_owner(group)
        pending = PendingReview(group, owner, asyncio.get_running_loop().create_future())
        generation = self.generation
        epoch = app.folder_access.state(group)
        folder = setting(app.db, 'folder')

        def guard():
            if (pending.invalid or generation != self.generation or not epoch[1] or epoch != app.folder_access.state(group)
                    or setting(app.db, 'folder') != folder or app.monitoring.ready_owner(group) != owner
                    or app.control.status() != {'group_id': group, 'status': 'verified'}):
                raise Blocked('Review no longer active')
            app.require_active_task(task)

        async def verify_access():
            if await app.control.require_access(group) != owner:
                raise Blocked('Owner changed')
            groups = await app.telegram.allowed_groups(int(folder))
            if task['group_id'] not in groups:
                await app.folder_access.revoke(task['group_id'])
                raise Blocked('Project access revoked')
            if group not in groups:
                raise Blocked(app.control.mark_unverified())
            guard()

        token = secrets.token_hex(TOKEN_BYTES)
        text = review_text(params, project, task['cwd'], token)
        if not text:
            raise Blocked('Unsafe review')
        await verify_access()
        self.pending[token] = pending
        try:
            prompt = int(await app.telegram.send_text(group, None, text, None, no_webpage=True, before_rpc=guard))
            guard()
            pending.prompt_id = prompt
            app.monitoring.remember_control(group, prompt)
            response = await pending.future
            guard()
            event, decision = response
            if prompt <= 0 or event['message_id'] <= prompt:
                raise Blocked('Unconfirmed review')
            await app.verify_review_project(task)
            for identity, expected in ((prompt, text), (event['message_id'], event['text'])):
                raw = await app.telegram.review_message(group, identity)
                if (raw.id != identity or raw.chat_id != group or raw.sender_id != owner
                        or raw.out is not True or raw.raw_text != expected or raw.edit_date or raw.fwd_from
                        or getattr(raw, 'via_bot_id', None) or getattr(raw, 'media', None)
                        or getattr(raw, 'from_scheduled', False)):
                    raise Blocked('Unverified review message')
                if identity == prompt:
                    sent = raw.date
                elif (raw.date.isoformat() != event.get('created_at') or raw.date < sent
                      or raw.date.timestamp() > time.time()):
                    raise Blocked('Stale decision')
            await verify_access()
            return decision
        finally:
            self.pending.pop(token, None)

    def receive(self, event):
        match = re.fullmatch(rf'[ \t]*#(?i:(approve|reject))[ \t]+({TOKEN_PATTERN})[ \t]*', event['text'])
        pending = match and self.pending.get(match[2])
        if (pending and not pending.future.done() and event['group_id'] == pending.group
                and event['message_id'] > pending.prompt_id
                and event['sender_id'] == event['account_id'] == pending.owner):
            decision = 'accept' if match[1].lower() == 'approve' else 'decline'
            pending.decision_id = event['message_id']
            pending.future.set_result((event, decision))
            return {'status': 'received'}
        return {'status': 'ignored'}

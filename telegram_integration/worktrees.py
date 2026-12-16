"""Owner-only, one-shot proposals for fresh project topics."""

import asyncio
import fcntl
import json
import re
import time
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from .authorization import check_codex, check_telegram
from .checkouts import VerifiedDestination, checkout
from .commands import command_name, command_source
from .contracts import Blocked, Message
from .orca import CheckoutPlan, OrcaCheckout
from .request_actions import claim
from .routing_commands import display


@dataclass(frozen=True)
class WorktreePrompt:
    message_id: int
    expires_at: float
    epoch: int
    plan: CheckoutPlan
    source: Message


class Worktrees:
    def __init__(self, app):
        self.app = app
        self.prompts = {}
        app.db.execute("""CREATE TABLE IF NOT EXISTS topic_worktrees (
            group_id INTEGER, topic_id INTEGER, project TEXT, branch TEXT, data TEXT,
            PRIMARY KEY(group_id,topic_id), UNIQUE(project,branch))""")

    def saved(self, group, topic):
        row = self.app.db.execute(
            'SELECT data FROM topic_worktrees WHERE group_id=? AND topic_id=?', (group, topic)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def allows_message(self, group, topic, message_id):
        """A delayed observation cannot acquire the newer checkout binding."""
        saved = self.saved(group, topic)
        if saved is None:
            return True
        cutoff = saved.get('confirmation_id')
        return type(cutoff) is int and message_id > cutoff

    async def route(self, group, topic, project):
        saved = self.saved(group, topic)
        if saved:
            if not saved.get('route') or saved['project']['project_id'] != project['project_id']:
                raise Blocked('Worktree creation or project identity needs local inspection')
            actual = await asyncio.to_thread(checkout, project, saved['branch'])
            if actual != saved['route']:
                raise Blocked('The bound worktree changed. Inspect it locally.')
            return actual
        rule = self.app.claims.policy.topic(group, topic)
        if rule is None:
            return project
        if rule['project_id'] != project['project_id']:
            raise Blocked('Worktree assignment differs from group project')
        return await asyncio.to_thread(checkout, project, rule['branch'])

    def _require_fresh_topic(self, group, topic):
        app = self.app
        if (
            self.saved(group, topic)
            or app.db.execute(
                'SELECT 1 FROM topic_tasks WHERE group_id=? AND topic_id=?', (group, topic)
            ).fetchone()
            or app.claims.policy.topic(group, topic) is not None
            or app.db.execute(
                """SELECT 1 FROM trigger_requests WHERE group_id=?
                    AND coalesce(json_extract(data,'$.source_topic_id'),json_extract(data,'$.topic_id'),?)=?""",
                (group, topic, topic),
            ).fetchone()
        ):
            raise Blocked('Use a fresh topic without requests or a linked chat.')

    async def _project(self, group):
        app = self.app
        await check_telegram(app)
        if await check_codex(app):
            raise Blocked('Check the original Codex account before creating a worktree.')
        project = await app._project(group, interactive=True)
        if project.get('status') != 'assigned':
            raise Blocked('Assign this group with #project first.')
        return project

    async def proposal(self, group, topic, branch):
        if not topic or topic == 1 or not re.fullmatch('[a-zA-Z][a-zA-Z0-9_-]{0,62}', branch):
            raise Blocked('Use #worktree new voice-messages in a fresh project topic.')
        self._require_fresh_topic(group, topic)
        project = await self._project(group)
        return await asyncio.to_thread(CheckoutPlan.inspect, project, branch)

    async def handle(self, event):
        is_proposal = command_name(event['text']) == '#worktree'
        app = self.app
        group, message = event['group_id'], event['message_id']
        source = await command_source(app, event)
        if not source:
            return dict(status='ignored')
        topic = source.topic_id
        scope = group, topic
        prompt = self.prompts.get(scope)
        if not is_proposal:
            if not prompt or source.reply_to_id != prompt.message_id:
                return None
            app.monitoring.remember_control(group, message)
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(event['created_at'])
        except (KeyError, ValueError, TypeError):
            return dict(status='ignored')
        if event['kind'] != 'new_message' or not timedelta(0) <= age <= timedelta(minutes=5):
            return dict(status='ignored')
        key = f'routing:{group}:{message}'
        if not claim(app, key):
            return dict(status='duplicate')

        async def send(text):
            await check_telegram(app)
            return await app._send_generated('text', group, message, text, topic, operation_key=key)

        if is_proposal:
            self.prompts.pop(scope, None)
            parts = source.text.split()
            try:
                branch = parts[2] if len(parts) == 3 and parts[1] == 'new' else ''
                plan = await self.proposal(group, topic, branch)
            except Blocked:
                await send(
                    'Use #worktree new voice-messages with a new branch in a fresh, assigned Git project topic.'
                )
                return dict(status='blocked')
            project = display(plan.project['name'], '')
            if not project or not plan.base.isprintable():
                await send('Cannot safely display this project or base. Check locally.')
                return dict(status='blocked')
            identity = await send(
                f'Project {project}\nBranch {branch}\nBase {plan.base} ({plan.commit})\n'
                'Manager Orca\nReply directly within 5 minutes. 1 confirms, 2 cancels.'
            )
            self.prompts[scope] = WorktreePrompt(
                int(identity), time.monotonic() + 300, app.folder_access.state(group)[0], plan, source
            )
            return dict(status='proposed')
        if (
            message <= prompt.message_id
            or time.monotonic() >= prompt.expires_at
            or source.text.strip() not in ('1', '2')
        ):
            return dict(status='ignored')
        self.prompts.pop(scope)
        if source.text.strip() == '2':
            await send('Worktree creation cancelled.')
            return dict(status='cancelled')
        # Keep the exclusive checkout lock across creation but let the monitor
        # service new admissions and revocations during the external RPC.
        try:
            with ExitStack() as locks:
                lock = locks.enter_context(app.execution_path.open('a+b'))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                operation = await self._reserve(group, topic, prompt, message)
                checkout_lock = locks.pop_all()
        except (Blocked, OSError):
            await send(
                'Cannot create now. Check Orca, project, branch and active tasks before proposing again.'
            )
            return dict(status='blocked')

        async def finish():
            try:
                with checkout_lock:
                    route = await operation.create()
                    await self._bind(group, topic, prompt, route)
            except Exception:
                if app.folder_access.state(group) == (prompt.epoch, 1):
                    await send('Checkout outcome needs local inspection. No automatic retry or cleanup.')
                return dict(status='blocked')
            await send('Worktree bound to this topic. Send #codex with your task.')
            return dict(status='bound')

        return {'_after_monitor': finish}

    async def _reserve(self, group, topic, prompt, confirmation):
        app = self.app
        if await app._read(group, prompt.source.message_id) != prompt.source:
            raise Blocked('Original command changed')
        if app.monitoring.requires_recovery() or await self._project(group) != prompt.plan.project:
            raise Blocked('Proposal changed')
        operation = await asyncio.to_thread(OrcaCheckout.prepare, prompt.plan)
        await app._access(group)
        if time.monotonic() >= prompt.expires_at:
            raise Blocked('Confirmation expired')
        # A crash at any point after reservation prevents a duplicate checkout.
        with app.db:
            app.db.execute('BEGIN IMMEDIATE')
            self._require_fresh_topic(group, topic)
            if app.folder_access.state(group) != (prompt.epoch, 1):
                raise Blocked('Folder access changed')
            plan = prompt.plan
            data = dict(asdict(plan), epoch=prompt.epoch, confirmation_id=confirmation)
            inserted = app.db.execute(
                'INSERT OR IGNORE INTO topic_worktrees VALUES (?,?,?,?,?)',
                (group, topic, plan.project['project_id'], plan.branch, json.dumps(data)),
            )
            if not inserted.rowcount:
                raise Blocked('Worktree already reserved')
        return operation

    async def _bind(self, group, topic, prompt, route):
        app = self.app
        if await self._project(group) != prompt.plan.project:
            raise Blocked('Assigned project changed during creation')
        projects = await asyncio.to_thread(app.catalog.refresh)
        VerifiedDestination.from_record(route).validate_catalog(projects)
        await app._access(group)
        with app.db:
            app.db.execute('BEGIN IMMEDIATE')
            if app.folder_access.state(group) != (prompt.epoch, 1):
                raise Blocked('Folder access changed')
            app.db.execute(
                "UPDATE topic_worktrees SET data=json_set(data,'$.route',json(?)) WHERE group_id=? AND topic_id=?",
                (json.dumps(route), group, topic),
            )

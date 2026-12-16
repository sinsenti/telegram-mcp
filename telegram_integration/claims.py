"""One local SQLite journal, with kernel-owned liveness for each execution slot."""

import asyncio
import fcntl
import json
from contextlib import asynccontextmanager
from pathlib import Path

from .checkouts import common_dir
from .contracts import Blocked


class Unresolved(Blocked):
    pass


class Occupied(Exception):
    pass


class Policy:
    def __init__(self, app):
        path = app.execution_path.parent / 'parallelism.json'
        try:
            config = json.loads(path.read_text())
        except FileNotFoundError:
            config = {}
        self.limit = config.get('max_concurrent_tasks', 3)
        if type(self.limit) is not int or not 1 <= self.limit <= 32:
            raise ValueError('max_concurrent_tasks must be an integer from 1 to 32')
        self.topics = config.get('worktrees', {})
        if not isinstance(self.topics, dict):
            raise ValueError('worktrees must be a mapping')
        for rule in self.topics.values():
            if not isinstance(rule, dict) or not all(
                isinstance(rule.get(k), str) and rule[k] for k in ('project_id', 'branch')
            ):
                raise ValueError('Each worktree requires a project_id and branch')
            keys = rule.get('exclusive_resources')
            if keys is not None and (
                not isinstance(keys, list) or not all(isinstance(k, str) and k.strip() for k in keys)
            ):
                raise ValueError('Invalid worktree resources')

    def topic(self, group, topic):
        return self.topics.get(f'{group}:{topic}')


def resources(task, policy):
    try:
        common = common_dir(task['cwd']) if task.get('cwd') else None
        unknown = bool(task.get('project_id') and not task.get('cwd'))
    except (Blocked, OSError, RuntimeError):
        common, unknown = None, True
    rule = policy.topic(task['group_id'], task.get('topic_id')) or {}
    checkout = task.get('checkout')
    keys = None
    if (
        checkout
        and checkout['common'] == common
        and rule.get('branch') == checkout['branch']
        and rule.get('project_id') == task.get('project_id')
    ):
        keys = rule.get('exclusive_resources')
    return dict(
        keys=keys,
        common=common,
        unknown=unknown,
        task=task['task_id'],
        group=task['group_id'],
        topic=task.get('topic_id'),
        chat=task.get('chat_id'),
        project=task.get('project_id'),
        paths=[str(Path(task[key]).resolve()) for key in ('cwd', 'folder') if task.get(key)],
    )


def same_resources(a, b):
    return all(a[k] == b[k] for k in ('paths', 'project', 'common', 'keys'))


def conflicts(a, b):
    # During observation the claim protects both the original and the current
    # location, without occupying paths outside either resource set.
    return any(
        _overlap(left, right)
        for left in (a, a.get('original'))
        if left
        for right in (b, b.get('original'))
        if right
    )


def _overlap(a, b):
    if a['unknown'] or b['unknown']:
        return True
    if any(a[k] and a[k] == b[k] for k in ('task', 'chat')):
        return True
    if set(a['keys'] or ()) & set(b['keys'] or ()):
        return True
    if any(a[k] and a[k] == b[k] for k in ('project', 'common')):
        if (
            a['keys'] is None
            or b['keys'] is None
            or a['project'] != b['project']
            or not a['common']
            or a['common'] != b['common']
        ):
            return True
    if a['group'] == b['group'] and a['topic'] == b['topic']:
        return True
    return any(
        x.is_relative_to(y) or y.is_relative_to(x)
        for x in map(Path, a['paths'])
        for y in map(Path, b['paths'])
    )


class Claims:
    def __init__(self, app):
        self.app = app
        self.policy = Policy(app)
        self.limit = self.policy.limit
        self.active = asyncio.Event()
        self.held = {}
        app.db.execute('CREATE TABLE IF NOT EXISTS execution_slots (slot INTEGER PRIMARY KEY, data TEXT)')

        app.db.execute(
            'CREATE TABLE IF NOT EXISTS intent_resources (task TEXT PRIMARY KEY, run INTEGER, data TEXT)'
        )

    def remember_intent(self, task):
        # Same commit as the external intent. Recovery observations must never
        # replace the original resolved paths with today's symlink targets.
        claim = self.held.get(task['task_id'])
        if claim and task.get('phase') in ('creating_chat', 'executing'):
            self.app.db.execute(
                """INSERT INTO intent_resources VALUES (?,?,?)
                ON CONFLICT(task) DO UPDATE SET run=excluded.run,data=excluded.data
                WHERE intent_resources.run < excluded.run""",
                (task['task_id'], task['run'], json.dumps(claim)),
            )

    def owns(self, task_id):
        return task_id in self.held

    def remember_waiter(self, event, task_id):
        # The request outlives the process and possibly the alias it observed.
        if task_id in self.held:
            event.setdefault('desktop_resources', self.held[task_id])

    def _open(self, slot):
        file = Path(f'{self.app.execution_path}.{slot}').open('a+b')
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            file.close()
            raise
        return file

    def _effective_limit(self, live):
        return min([self.limit] + [item['limit'] for item in live.values()])

    def capacity(self):
        with self.app.db as db:
            db.execute('BEGIN IMMEDIATE')
            live = self.live()
            return dict(limit=self._effective_limit(live), active=len(live))

    def live(self):
        # Caller holds BEGIN IMMEDIATE. Neither reuse nor deletion can race the
        # liveness probe. Never unlink slot files or expire a long-running turn.
        db = self.app.db
        live = {}
        for slot, data in db.execute('SELECT slot,data FROM execution_slots').fetchall():
            try:
                self._open(slot).close()
            except BlockingIOError:
                live[slot] = json.loads(data)
            else:
                db.execute('DELETE FROM execution_slots WHERE slot=?', (slot,))
        return live

    async def verify(self, task):
        held = self.held[task['task_id']]
        current = await asyncio.to_thread(resources, task, self.policy)
        if held['unknown'] or current['unknown'] or 'original' in held or not same_resources(held, current):
            raise Blocked('Working directory or resource ownership changed')

    async def check_live(self, task):
        claim = await asyncio.to_thread(resources, task, self.policy)
        with self.app.db as db:
            db.execute('BEGIN IMMEDIATE')
            if any(conflicts(claim, other) for other in self.live().values()):
                raise Occupied('Destination already in use')

    def _snapshot(self):
        db = self.app.db
        # A Desktop writer consumes no local slot but keeps the checkout
        # unavailable. Only its original request may probe for release.
        waiters = db.execute("""
            SELECT r.sequence, t.data, json_extract(r.data,'$.desktop_resources'), r.status
            FROM trigger_requests r
            LEFT JOIN topic_tasks b ON b.group_id=r.group_id
                AND b.topic_id=json_extract(r.data,'$.source_topic_id')
            LEFT JOIN tasks t ON t.id=coalesce(json_extract(r.data,'$.task_id'),b.task_id)
            WHERE r.status IN ('pending','running')
              AND json_extract(r.data,'$.outcome.phase')='waiting_for_chat'
        """).fetchall()
        external = db.execute("""
            SELECT t.id, t.data, i.data FROM tasks t LEFT JOIN intent_resources i
                ON i.task=t.id AND i.run=json_extract(t.data,'$.run')
            WHERE json_extract(t.data,'$.phase') IN ('creating_chat','executing')
        """).fetchall()
        return waiters, external

    def _resolve(self, task, snapshot):
        # This runs on a worker thread. Use only copied rows and immutable
        # configuration, never the application's SQLite connection.
        claim = resources(task, self.policy)
        rows = {data for group in snapshot for _, data, *_ in group if data}
        return claim, {data: resources(json.loads(data), self.policy) for data in rows}

    def _reserve(self, task, claim, sequence, resume, snapshot, resolved):
        db = self.app.db
        waiters, external = snapshot
        live = self.live()
        if resume and task.get('phase') in ('creating_chat', 'executing'):
            prior = db.execute(
                'SELECT data FROM intent_resources WHERE task=? AND run=?', (claim['task'], task['run'])
            ).fetchone()
            if prior:
                original = json.loads(prior[0])
                if not same_resources(claim, original):
                    claim['original'] = original
        if any(conflicts(claim, other) for other in live.values()):
            raise Occupied('Destination already in use')
        current = db.execute('SELECT data FROM tasks WHERE id=?', (claim['task'],)).fetchone()
        if current:
            saved = json.loads(current[0])
            if any(
                saved.get(k) != task.get(k) for k in ('run', 'phase', 'status', 'chat_id', 'cwd', 'folder')
            ):
                raise Occupied('Task changed while acquiring ownership')
        elif (
            task.get('project_id')
            and db.execute(
                'SELECT 1 FROM topic_tasks WHERE group_id=? AND topic_id=?',
                (claim['group'], claim['topic']),
            ).fetchone()
        ):
            raise Occupied('Topic acquired a binding')
        for waiting, data, original, status in waiters:
            prior = json.loads(original) if original else None
            recovering_probe = (
                resume and status == 'running' and data and resolved[data]['task'] == claim['task']
            )
            if waiting == sequence or recovering_probe:
                if prior and not same_resources(claim, prior):
                    raise Occupied('Desktop checkout changed while waiting')
                continue
            if not data or conflicts(claim, resolved[data]) or prior and conflicts(claim, prior):
                raise Occupied('Waiting for Desktop writer')
        owners = {item['task'] for item in live.values()}
        for identity, data, original in external:
            if identity in owners or resume and identity == claim['task']:
                continue
            other = resolved[data]
            if conflicts(claim, other) or original and conflicts(claim, json.loads(original)):
                raise Unresolved('Previous task requires recovery')
            owners.add(identity)
        limit = self._effective_limit(live)
        if len(live) >= limit or (
            len(owners) >= limit and not (resume and task.get('phase') in ('executing', 'creating_chat'))
        ):
            raise Occupied('Task capacity in use')
        if sequence or (not resume and task.get('project_id')):
            prior = db.execute(
                """SELECT 1 FROM trigger_requests WHERE group_id=? AND (? IS NULL OR sequence<?)
                AND status IN ('pending','running','uncertain')
                AND COALESCE(json_extract(data,'$.source_topic_id'),json_extract(data,'$.topic_id'),?)=?""",
                (task['group_id'], sequence, sequence, task.get('topic_id'), task.get('topic_id')),
            ).fetchone()
            if prior:
                raise Occupied('Earlier request in chat')
        slot = next(i for i in range(self.limit) if i not in live)
        handle = self._open(slot)
        db.execute('INSERT INTO execution_slots VALUES (?,?)', (slot, json.dumps(claim)))
        return handle

    @asynccontextmanager
    async def hold(self, task, sequence=None, *, resume=False):
        db = self.app.db
        # Git can be arbitrarily slow. Resolve outside the event loop and
        # writer transaction, then compare the same rows under the writer lock.
        for _ in range(3):
            snapshot = self._snapshot()
            claim, resolved = await asyncio.to_thread(self._resolve, task, snapshot)
            claim.update(sequence=sequence, limit=self.limit)
            with db:
                db.execute('BEGIN IMMEDIATE')
                if self._snapshot() != snapshot:
                    continue
                handle = self._reserve(task, claim, sequence, resume, snapshot, resolved)
            break
        else:
            raise Occupied('Execution state changed during resource lookup')
        self.held[claim['task']] = claim
        self.active.set()
        try:
            yield
        finally:
            handle.close()
            del self.held[claim['task']]
            if not self.held:
                self.active.clear()

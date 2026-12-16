"""Local listener observations. Reading health never starts an adapter."""
import asyncio
from contextlib import closing, contextmanager
import fcntl
import json
import os
import shutil
import sqlite3
import tempfile
import time


CHECK_INTERVAL = 60
STALE_AFTER = 120
STABLE_RUNTIME = 300


def _owner(local, name):
    try:
        with (local / name).open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return 'running'
    except FileNotFoundError:
        pass
    except OSError:
        return 'unknown'
    return 'stopped'


def _snapshot(local):
    try:
        data = json.loads((local / 'health.json').read_text())
        if isinstance(data, dict) and isinstance(data.get('checked_at'), (int, float)):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _blockers(local, stopped):
    database = (local / 'state.sqlite').absolute().as_uri() + '?mode=ro'
    try:
        with closing(sqlite3.connect(database, uri=True, timeout=0.1)) as db:
            return dict(db.execute("""
                WITH pending AS (
                    SELECT json_extract(data, '$.status') AS status,
                           json_extract(data, '$.phase') AS phase FROM tasks
                ), blockers AS (
                    SELECT CASE
                        WHEN status = 'paused' THEN 'paused'
                        WHEN phase = 'reporting' THEN 'delivery'
                        WHEN phase IN ('executing', 'creating_chat') THEN 'execution'
                        ELSE 'attention'
                    END AS reason FROM pending
                    WHERE phase IS NOT NULL AND status NOT IN ('linked', 'finished', 'cancelled')
                        AND (? OR status IN ('paused', 'blocked'))
                    UNION ALL
                    SELECT 'request' FROM trigger_requests
                    WHERE (status = 'uncertain' OR (? AND status = 'running'))
                        AND json_extract(data, '$.task_id') IS NULL
                    UNION ALL SELECT 'send' FROM generated_sends WHERE status != 'confirmed'
                    UNION ALL SELECT 'held' FROM held_events
                )
                SELECT reason, COUNT(*) FROM blockers GROUP BY reason
            """, (stopped, stopped)))
    except sqlite3.Error:
        return 'unknown'


def read_health(local, *, now=None):
    listener = _owner(local, 'listener.lock')
    supervisor = _owner(local, 'session.lock')
    failures = 0
    if supervisor == 'running':
        try:
            status = json.loads((local / 'supervisor.json').read_text())
            if status['state'] in ('running', 'backoff', 'crash_loop'):
                supervisor = status['state']
                if supervisor != 'running' or time.monotonic() - status['since'] < STABLE_RUNTIME:
                    failures = int(status['failures'])
        except (OSError, ValueError, TypeError, KeyError):
            supervisor = 'unknown'
    data = _snapshot(local)
    now = time.time() if now is None else now
    fresh = data and 0 <= now - data['checked_at'] < STALE_AFTER
    report = dict(listener=listener, supervisor=supervisor, crash_count=failures,
                  checked_at=data.get('checked_at'),
                  snapshot='fresh' if fresh else 'stale' if data else 'unknown',
                  last_sync=data.get('last_sync'))
    for key in ('connection', 'authorization', 'dispatch', 'refresh', 'codex'):
        report[key] = data.get(key, 'unknown') if fresh and listener == 'running' else 'unknown'
    if fresh and listener == 'running':
        # Keep individual states for supervision, but expose a single summary
        # in the CLI and #health. A busy sibling must not hide a failed worker.
        dispatch = [state for name, state in data.items() if name == 'dispatch' or name.startswith('dispatch-')]
        for state in ('stalled', 'exited', 'active_turn'):
            if state in dispatch:
                report['dispatch'] = state
                break
        report['worker_attention'] = data.get('worker_attention', [])
    if listener == 'stopped':
        report['connection'] = 'disconnected'
    report['recovery_blockers'] = _blockers(local, listener == 'stopped')
    from .reconnection import TELEGRAM_HELP
    from .authorization import sign_in_required
    database = (local / 'state.sqlite').absolute().as_uri() + '?mode=ro'
    try:
        with closing(sqlite3.connect(database, uri=True, timeout=0.1)) as db:
            report['sign_in_required'] = sign_in_required(db)
    except sqlite3.Error:
        report['sign_in_required'] = {}
    if data.get('authorization') == 'unauthorized':
        report['sign_in_required']['telegram'] = TELEGRAM_HELP
    return report


class ListenerHealth:
    def __init__(self, local, *, clock=time.time, sleep=asyncio.sleep):
        self.local = local
        self.clock = clock
        self.sleep = sleep
        self.checked = asyncio.Event()
        self.workers = {}
        self.waiting = set()
        self.restart = None
        self.activity_at = {}
        self.failures = {}
        self.codex = None
        self.data = dict(last_sync=_snapshot(local).get('last_sync'))
        self.check()

    def connection(self, connected, authorized=None):
        self.data['connection'] = 'connected' if connected else 'disconnected'
        self.data['authorization'] = {True: 'authorized', False: 'unauthorized',
                                      None: 'unknown'}[authorized]
        self.check()

    def synced(self):
        self.data['last_sync'] = self.clock()
        self.check()

    def workers_started(self, codex, *, restart=None, **workers):
        self.restart = restart
        self.codex = codex
        self.workers = workers
        for name in workers:
            self.activity(name)
        self.check()

    def workers_stopped(self):
        for name in self.workers:
            self.data[name] = 'stopped'
        self.workers.clear()
        self.failures.clear()
        self.restart = None
        self.codex = None
        self.check()

    @contextmanager
    def waiting_for_work(self, name):
        """A spare dispatcher waiting for startup or a claim has no action to time out."""
        self.waiting.add(name)
        try:
            yield
        finally:
            self.waiting.discard(name)
            self.activity_at[name] = self.clock()

    def activity(self, name, *, success=True):
        if success:
            self.failures.pop(name, None)
        else:
            self.failures[name] = self.failures.get(name, 0) + 1
        self.activity_at[name] = self.clock()

    async def watch(self):
        while True:
            await self.sleep(CHECK_INTERVAL)
            self.check(periodic=True)
            self.checked.set()
            for name, task in self.workers.items():
                # Allow cancellation cleanup to retain ownership across ticks.
                # A replacement is safe only once the old task has exited.
                if self.restart and self.data[name] == "stalled" and not task.cancelling():
                    task.cancel()
                if self.restart and task.done():
                    if not task.cancelled():
                        task.exception()
                    self.workers[name] = self.restart(name)
                    self.activity_at[name] = self.clock()

    def _owns_turn(self, name, task):
        if not name.startswith('dispatch'):
            return False
        active_for = getattr(self.codex, 'turn_active_for', None)
        if active_for is not None:
            return active_for(task)
        # Adapters exposing only one active turn support the primary worker.
        return name == 'dispatch' and getattr(self.codex, 'active_turn', False)

    def check(self, *, periodic=False):
        self.data['checked_at'] = self.clock()
        self.data['codex'] = 'installed' if shutil.which('codex') else 'unavailable'
        for name, task in self.workers.items():
            if task.done():
                status = 'exited'
            elif name in self.waiting:
                status = 'active'
            elif self._owns_turn(name, task):
                status = 'active_turn'
                self.activity(name)
                self.data['codex'] = 'active'
            elif self.data['checked_at'] - self.activity_at[name] >= STALE_AFTER:
                status = 'stalled'
            else:
                status = 'active'
            self.data[name] = status
            if periodic and status in ('stalled', 'exited'):
                self.failures[name] = self.failures.get(name, 0) + 1
        self.data['worker_attention'] = sorted({name.split('-')[0] for name, count in self.failures.items() if count >= 2})
        with tempfile.NamedTemporaryFile('w', dir=self.local, delete=False) as output:
            json.dump(self.data, output)
        os.replace(output.name, self.local / 'health.json')

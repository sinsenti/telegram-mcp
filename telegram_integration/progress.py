"""One optional, silent receipt per monitored request."""
import asyncio
import fcntl
import inspect
from contextlib import asynccontextmanager
import secrets
import time

from telethon.errors import FloodError

from .authorization import setting
from .contracts import MissingMessage, TELEGRAM_TEXT_BYTES
from .progress_client import progress_rpc


def _receipt(header, preview):
    if not preview:
        return header
    # Include the stage, elapsed time and newline in the same Telegram budget.
    raw = (header + '\n' + preview).encode('utf-16-le', errors='replace')
    if len(raw) <= TELEGRAM_TEXT_BYTES:
        return raw.decode('utf-16-le')
    # Drop a dangling high surrogate if the last character straddles the cut.
    return raw[:TELEGRAM_TEXT_BYTES - 2].decode('utf-16-le', errors='ignore') + '…'


class _FloodDeferred(Exception):
    """Another client received a flood wait while this send was preparing."""


class Progress:
    def __init__(self, app):
        self.app = app
        self.retry_after = {}
        # Absence means uncertain for legacy unacknowledged sends.
        app.db.execute("CREATE TABLE IF NOT EXISTS prepared_receipts (sequence INTEGER PRIMARY KEY)")
        app.db.execute("""CREATE TABLE IF NOT EXISTS pending_receipt_edits (
            sequence INTEGER PRIMARY KEY, text TEXT, status TEXT
        )""")
        self._previews = {}
        self._next_preview = {}
        self.wake = asyncio.Event()
        self.flush_at = None
        self.dispatchers = 0
        self.timer = None
        self.refreshing = False
        app.db.execute("""
            CREATE TABLE IF NOT EXISTS request_progress (
                sequence INTEGER PRIMARY KEY, started REAL, random_id INTEGER UNIQUE,
                message_id INTEGER, stage TEXT, changed REAL, initial_text TEXT,
                rendered TEXT, terminal TEXT, retired INTEGER DEFAULT 0
            )
        """)

    def admit(self, sequence):
        self.app.db.execute("INSERT INTO request_progress(sequence, started) VALUES (?, ?)",
                            (sequence, time.time()))

    def possible_receipt(self, item):
        # Exclude an exact reply while awaiting Telegram's identity mapping.
        # Text alone must never authorize edits or confirm delivery.
        return item.reply_to_id and self.app.db.execute("""
            SELECT 1 FROM request_progress p JOIN trigger_requests r USING(sequence)
            WHERE p.message_id IS NULL AND group_id=? AND r.message_id=? AND initial_text=?
        """, (item.group_id, item.reply_to_id, item.text)).fetchone() is not None

    def acknowledge(self, random_id, message):
        app = self.app
        row = app.db.execute("""
            SELECT group_id FROM request_progress JOIN trigger_requests USING(sequence)
            WHERE random_id=?
        """, (random_id,)).fetchone()
        if not row:
            return False
        with app.db:
            app.db.execute("UPDATE request_progress SET message_id=? WHERE random_id=?",
                           (int(message), random_id))
            app.db.execute("INSERT OR IGNORE INTO generated_messages VALUES (?, ?)", (row[0], int(message)))
        return True

    @asynccontextmanager
    async def during_dispatch(self):
        """Keep elapsed time current when a turn outlasts the refresh worker's checks."""
        if not hasattr(self.app.telegram, 'send_progress'):
            yield
            return

        async def tick():
            while self.timer is asyncio.current_task():
                due = self.app.db.execute("""
                    SELECT MIN(changed) FROM request_progress JOIN trigger_requests USING(sequence)
                    WHERE status IN ('pending', 'running') AND NOT retired
                """).fetchone()[0]
                delay = max(1, due + 60 - time.time()) if due else 60
                if self.flush_at is not None:
                    delay = min(delay, max(0, self.flush_at - time.time()))
                try:
                    async with asyncio.timeout(delay):
                        await self.wake.wait()
                except TimeoutError:
                    pass
                if self.timer is not asyncio.current_task():
                    return
                self.wake.clear()
                self.flush_at = None
                await self.refresh()

        self.dispatchers += 1
        if self.timer is None:
            self.wake.clear()
            self.timer = asyncio.create_task(tick())
        try:
            yield
        finally:
            self.dispatchers -= 1
            if not self.dispatchers:
                # The last dispatcher drains any submitted edit and its flood
                # response. Another turn can start with a fresh timer meanwhile.
                timer, self.timer = self.timer, None
                self.flush_at = None
                self.wake.set()
                await asyncio.gather(timer, return_exceptions=True)

    async def commentary(self, request_id, turn_id, text):
        # Bound each turn independently. The final UTF-16 budget includes the header.
        self._previews[request_id, turn_id] = text[:TELEGRAM_TEXT_BYTES // 2]
        self.wake.set()

    def finish_turn(self, request_id, turn_id):
        self._previews.pop((request_id, turn_id), None)
        self._next_preview.pop((request_id, turn_id), None)

    async def refresh(self):
        app = self.app
        if not hasattr(app.telegram, 'send_progress'):
            return
        # A concurrent command must not wait on a slow edit. The current owner
        # rereads the queue so that an earlier edit cannot win over completion.
        if self.refreshing:
            self.dirty = True
            return
        self.refreshing = True
        try:
            while True:
                self.dirty = False
                await self._refresh_once()
                if not self.dirty:
                    return
        finally:
            self.refreshing = False

    async def _refresh_once(self):
        app = self.app
        rows = app.db.execute("""
            SELECT sequence, group_id, r.message_id, json_extract(r.data, '$.topic_id'),
                   account_id, status, random_id, p.message_id, rendered,
                   started, stage, changed, coalesce(json_extract(t.data, '$.phase'), json_extract(r.data, '$.outcome.phase')),
                   json_extract(t.data, '$.turn_id'), json_extract(t.data, '$.cancel_request.status'),
                   json_extract(t.data, '$.client_request_id'), prepared.sequence, t.id
            FROM request_progress p JOIN trigger_requests r USING(sequence)
            LEFT JOIN prepared_receipts prepared USING(sequence)
            LEFT JOIN tasks t ON t.id=json_extract(r.data, '$.task_id')
            WHERE NOT retired AND status != 'paused' AND terminal IS NOT status ORDER BY sequence
        """).fetchall()
        position = 0
        for (seq, group, source, topic, account, status, random_id, message, rendered,
             started, previous, changed, phase, turn, cancellation, request_id, prepared, task_id) in rows:
            active = status in ('pending', 'running')
            if active:
                position += 1
            # Only the execution owner sees commentary for this turn. An idle
            # client must not interpret its missing preview as a request to clear it.
            if status == 'running' and task_id and not app.claims.owns(task_id):
                continue
            if active and phase == 'waiting_for_chat':
                stage = f'Waiting for chat · Queue position {position}'
            elif status == 'pending':
                stage = f'Accepted · Queue position {position}'
            elif status == 'running':
                stage = 'Preparing'
                if phase == 'reporting':
                    stage = 'Delivering'
                if phase == 'executing' and turn:
                    stage = 'Running'
                    if cancellation in ('requested', 'uncertain', 'rejected'):
                        stage = 'Interruption ' + cancellation
            elif status == 'blocked' and phase == 'reporting':
                stage = 'Delivery incomplete'
            elif status == 'uncertain':
                stage = 'Interruption uncertain' if cancellation else 'Outcome uncertain'
            else:
                stage = status.capitalize()
            now = time.time()
            if previous == stage and self.retry_after.get(seq, 0) > now:
                continue
            self.retry_after.pop(seq, None)
            preview = ''
            key = request_id, turn
            if message is not None and stage == 'Running':
                preview = self._previews.get(key, '')
            # Compare at the old elapsed time so a clipped update doesn't cause
            # another edit on every refresh. Re-budget when the header changes.
            old_header = (rendered or '').partition('\n')[0]
            preview_changed = _receipt(old_header, preview) != (rendered or '')
            deadline = self._next_preview.get(key, 0)
            if stage == 'Running' and preview_changed and now < deadline:
                if self.flush_at is None or self.flush_at > deadline:
                    self.flush_at = deadline
                    if self.timer is not asyncio.current_task():
                        self.wake.set()
                continue
            if previous != stage or (active and (now - changed >= 60 or preview_changed)):
                changed = now
                with app.db:
                    if not app.db.execute("""
                        UPDATE request_progress SET stage=?, changed=?, terminal=NULL
                        WHERE sequence=? AND rendered IS ? AND NOT retired
                        AND EXISTS (SELECT 1 FROM trigger_requests WHERE sequence=? AND status=?)
                    """, (stage, changed, seq, rendered, seq, status)).rowcount:
                        continue
            minutes, seconds = divmod(max(0, int(changed - started)), 60)
            duration = f'{minutes}m {seconds:02d}s' if minutes else f'{seconds}s'
            text = _receipt(f'{stage} · {duration}', preview)
            # Freeze terminal duration at the transition, even if delivery has to wait.
            if now < float(setting(app.db, 'progress_flood_until') or 0):
                continue
            if text == rendered or app.control.is_group(group) or (random_id is not None and message is None and not prepared):
                continue
            submitted = False
            try:
                async with asyncio.timeout(3), progress_rpc():
                    if message is not None:
                        await self._edit(seq, group, account, message, text, status, rendered)
                        if stage == 'Running' and preview_changed and key in self._previews:
                            self._next_preview[key] = time.time() + 5
                        continue
                    if account != await app.telegram.self_id():
                        continue
                    await app._access(group)
                    if not app.monitoring.delivery_allowed(seq):
                        continue
                    random_id = random_id if random_id is not None else secrets.randbits(63)
                    with app.db:
                        if not prepared:
                            claimed = app.db.execute("""
                                UPDATE request_progress SET random_id=? WHERE sequence=? AND random_id IS NULL
                            """, (random_id, seq)).rowcount
                            if not claimed:
                                continue
                            app.db.execute("INSERT INTO prepared_receipts VALUES (?)", (seq,))
                        app.db.execute("""
                            UPDATE request_progress SET initial_text=? WHERE sequence=?
                            AND sequence IN (SELECT sequence FROM prepared_receipts)
                        """, (text, seq))

                    def before_rpc():
                        nonlocal submitted
                        if time.time() < float(setting(app.db, 'progress_flood_until') or 0):
                            raise _FloodDeferred
                        # A crash beyond this point may have posted a message.
                        with app.db:
                            if not app.db.execute("DELETE FROM prepared_receipts WHERE sequence=?", (seq,)).rowcount:
                                raise RuntimeError('Receipt was already submitted')
                        submitted = True
                    send = app.telegram.send_progress
                    options = {'random_id': random_id}
                    if 'before_rpc' in inspect.signature(send).parameters:
                        options['before_rpc'] = before_rpc
                    else:
                        before_rpc()
                    message = await send(group, source, text, topic, **options)
                    self.acknowledge(random_id, message)
                    # A second client could have completed while the initial
                    # send was awaiting its Telegram identity.
                    with app.db:
                        saved = app.db.execute("""
                            UPDATE request_progress SET rendered=?, terminal=?
                            WHERE sequence=? AND rendered IS NULL AND NOT retired
                            AND EXISTS (SELECT 1 FROM trigger_requests WHERE sequence=? AND status=?)
                        """, (text, None if active else status, seq, seq, status)).rowcount
                    if not saved:
                        self.dirty = True
            except _FloodDeferred:
                continue
            except FloodError as error:
                # Applies to all receipts on this account, not to result delivery.
                until = time.time() + max(1, getattr(error, 'seconds', 60))
                with app.db:
                    if submitted:
                        # Telegram explicitly rejected our initial send. Reuse its
                        # identity, never rearm a timeout or someone else's send.
                        app.db.execute('''
                            INSERT OR IGNORE INTO prepared_receipts
                            SELECT sequence FROM request_progress
                            WHERE sequence=? AND random_id=? AND message_id IS NULL AND NOT retired
                        ''', (seq, random_id))
                    app.db.execute("INSERT INTO settings VALUES ('progress_flood_until', ?) "
                                   "ON CONFLICT(key) DO UPDATE SET value=max(CAST(value AS REAL), ?)",
                                   (until, until))
            except MissingMessage:
                with app.db:
                    app.db.execute('UPDATE request_progress SET retired=1 WHERE sequence=?', (seq,))
            except Exception:
                # The result and the execution have independent delivery obligations.
                self.retry_after[seq] = now + 60

    async def _edit(self, sequence, group, account, message, text, status, rendered):
        """Publish the latest eligible edit without waiting for another client's RPC."""
        app = self.app
        with app.db:
            if not app.db.execute("""
                INSERT OR REPLACE INTO pending_receipt_edits
                SELECT sequence, ?, status FROM request_progress p JOIN trigger_requests USING(sequence)
                WHERE sequence=? AND status=? AND rendered IS ? AND p.message_id=? AND NOT retired
            """, (text, sequence, status, rendered, message)).rowcount:
                return

        # A previous queue update may be in flight while another process
        # finishes the turn. The current editor drains any superseding text.
        path = app.execution_path.with_suffix(f'.receipt-{sequence}.lock')
        while True:
            with path.open('a+b') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                if account != await app.telegram.self_id():
                    return
                await app._access(group)
                row = app.db.execute("""
                    SELECT e.text, e.status FROM pending_receipt_edits e
                    JOIN trigger_requests r USING(sequence) JOIN request_progress p USING(sequence)
                    WHERE sequence=? AND e.status=r.status AND r.status!='paused'
                        AND p.message_id=? AND NOT p.retired
                """, (sequence, message)).fetchone()
                if not row or time.time() < float(setting(app.db, 'progress_flood_until') or 0):
                    return
                latest, state = row
                await app.telegram.edit_progress(group, message, latest)
                terminal = None if state in ('pending', 'running') else state
                with app.db:
                    app.db.execute("UPDATE request_progress SET rendered=?, terminal=? WHERE sequence=?",
                                   (latest, terminal, sequence))
                    app.db.execute("DELETE FROM pending_receipt_edits WHERE sequence=? AND text=? AND status=?",
                                   (sequence, latest, state))
            if not app.db.execute("SELECT 1 FROM pending_receipt_edits WHERE sequence=?", (sequence,)).fetchone():
                return

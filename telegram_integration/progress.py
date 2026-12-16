"""One optional, silent receipt per monitored request."""
import asyncio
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


class Progress:
    def __init__(self, app):
        self.app = app
        self.retry_after = {}
        # Absence means uncertain for legacy unacknowledged sends.
        app.db.execute("CREATE TABLE IF NOT EXISTS prepared_receipts (sequence INTEGER PRIMARY KEY)")
        self.preview = None
        self.wake = asyncio.Event()
        self.next_preview_edit_at = 0
        self.flush_at = None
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

        stopping = False

        async def tick():
            while not stopping:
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
                self.wake.clear()
                if stopping:
                    return
                self.flush_at = None
                await self.refresh()

        timer = asyncio.create_task(tick())
        try:
            yield
        finally:
            self.preview = None
            # Drain a submitted edit (including any flood response) before a
            # terminal refresh. Result delivery has already run independently.
            stopping = True
            self.wake.set()
            await asyncio.gather(timer, return_exceptions=True)
            self.wake.clear()
            self.next_preview_edit_at = 0
            self.flush_at = None

    async def commentary(self, request_id, turn_id, text):
        # No longer prefix can fit, even if every character takes just one unit.
        self.preview = (request_id, turn_id, text[:TELEGRAM_TEXT_BYTES // 2])
        self.wake.set()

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
                   json_extract(t.data, '$.client_request_id'), prepared.sequence
            FROM request_progress p JOIN trigger_requests r USING(sequence)
            LEFT JOIN prepared_receipts prepared USING(sequence)
            LEFT JOIN tasks t ON t.id=json_extract(r.data, '$.task_id')
            WHERE NOT retired AND status != 'paused' AND terminal IS NOT status ORDER BY sequence
        """).fetchall()
        position = 0
        for (seq, group, source, topic, account, status, random_id, message, rendered,
             started, previous, changed, phase, turn, cancellation, request_id, prepared) in rows:
            active = status in ('pending', 'running')
            if active:
                position += 1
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
            if message is not None and stage == 'Running' and self.preview and self.preview[:2] == (request_id, turn):
                preview = self.preview[2]
            # Compare at the old elapsed time so a clipped update doesn't cause
            # another edit on every refresh. Re-budget when the header changes.
            old_header = (rendered or '').partition('\n')[0]
            preview_changed = _receipt(old_header, preview) != (rendered or '')
            if stage == 'Running' and preview_changed and now < self.next_preview_edit_at:
                self.flush_at = self.next_preview_edit_at
                continue
            if previous != stage or (active and (now - changed >= 60 or preview_changed)):
                changed = now
                with app.db:
                    app.db.execute("UPDATE request_progress SET stage=?, changed=?, terminal=NULL WHERE sequence=?",
                                   (stage, changed, seq))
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
                    if account != await app.telegram.self_id():
                        continue
                    await app._access(group)
                    if not app.monitoring.delivery_allowed(seq):
                        continue
                    if message is None:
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
                    else:
                        await app.telegram.edit_progress(group, message, text)
                        if stage == 'Running' and preview_changed:
                            self.next_preview_edit_at = time.time() + 5
                    with app.db:
                        app.db.execute("UPDATE request_progress SET rendered=?, terminal=? WHERE sequence=?",
                                       (text, None if active else status, seq))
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

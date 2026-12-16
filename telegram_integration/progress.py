"""One optional, silent receipt per monitored request."""
import asyncio
import fcntl
import inspect
from contextlib import asynccontextmanager
import re
import secrets
import time

from .contracts import MissingMessage


# Render complete plain prose only. Withhold the entire update on markers of
# structured results, commands, paths, credentials or raw diagnostics.
_UNSAFE = re.compile(
    r"[^\w\s.,!?()'’“”–—…-]|\w{32}|\d{7}|\b(?:sk-|gh[pousr]_|github_pat_)"
    r"|(?:token|secret|password|passwd|credential|bearer|authorization|cookie|"
    r"(?:api|private|access)[ _-]?key|traceback|exception|\w+Error\b|stderr|stdout)",
    re.IGNORECASE,
)


def _safe_prose(text):
    # Leave room for the stage and duration even for supplementary characters.
    return (isinstance(text, str) and 0 < len(text) <= 2000 and text.strip()
            and all(c.isprintable() or c == '\n' for c in text)
            and not _UNSAFE.search(text))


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
            while True:
                due = self.app.db.execute("""
                    SELECT MIN(changed) FROM request_progress JOIN trigger_requests USING(sequence)
                    WHERE status IN ('pending', 'running') AND NOT retired
                """).fetchone()[0]
                await asyncio.sleep(max(1, due + 60 - time.time()) if due else 60)
                await self.refresh()

        timer = asyncio.create_task(tick())
        try:
            yield
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)

    async def commentary(self, request_id, turn_id, text):
        self._previews[request_id, turn_id] = text if _safe_prose(text) else ""
        await self.refresh()

    def finish_turn(self, request_id, turn_id):
        self._previews.pop((request_id, turn_id), None)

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
            if stage == 'Running':
                preview = self._previews.get((request_id, turn), '')
            if previous != stage or (active and (now - changed >= 60
                    or preview != (rendered or '').partition('\n')[2])):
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
            text = f'{stage} · {duration}'
            if preview:
                text += '\n' + preview
            if text == rendered or app.control.is_group(group) or (random_id is not None and message is None and not prepared):
                continue
            try:
                async with asyncio.timeout(3):
                    if message is not None:
                        await self._edit(seq, group, account, message, text, status, rendered)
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
                        # A crash beyond this point may have posted a message.
                        with app.db:
                            if not app.db.execute("DELETE FROM prepared_receipts WHERE sequence=?", (seq,)).rowcount:
                                raise RuntimeError('Receipt was already submitted')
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
                if not row:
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

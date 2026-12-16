"""Private listener diagnostics. Only fixed event and status names enter logging."""
import argparse
import asyncio
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
import gzip
import logging
import os
from pathlib import Path
import re
import shutil
import time


_EVENTS = frozenset("""
    monitor_enable monitor_refresh monitor_catch_up sync_references recover
    dispatch_pending new_message edited_message folder_changed telegram_send_ack
    dispatch_worker refresh_worker
""".split())
_STATUSES = frozenset("""
    monitoring caught_up synchronized recovered confirmed pending admitted duplicate
    ignored held cancelled blocked finished failed paused running busy idle unresolved
    linked chat_choice project_choice unknown
""".split())


class Diagnostics(logging.Handler):
    def __init__(self, local, *, debug=False):
        super().__init__()
        self.directory = Path(local) / 'logs'
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink():
            raise ValueError('Unsafe log directory')
        self.directory.chmod(0o700)
        self.path = self.directory / 'listener.log'
        # Stay isolated from root, Telethon and asyncio records, including exceptions.
        self._logger = logging.Logger('listener', logging.DEBUG if debug else logging.INFO)
        self._logger.addHandler(self)
        (self.directory / 'listener.partial').unlink(missing_ok=True)
        self.maintain()

    def maintain(self, incoming=0):
        now = time.time()
        self._rotate(now, incoming)
        archives = []
        total = incoming + (self.path.stat().st_size if self.path.exists() else 0)
        for path in self.directory.glob('listener-*.log.gz'):
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_mode & 0o077:
                path.chmod(0o600)
            total += stat.st_size
            archives.append((stat.st_mtime_ns, path, stat.st_size))
        for modified, path, size in sorted(archives):
            if total <= 100_000_000 and modified / 1e9 >= now - 14 * 86400:
                break
            path.unlink()
            total -= size

    def record(self, action, outcome):
        status = outcome.get('status')
        if type(action) is not str or action not in _EVENTS:
            action = 'unknown'
        if type(status) is not str or status not in _STATUSES:
            status = 'unknown'
        level = logging.INFO
        if status in ('blocked', 'failed', 'unresolved'):
            level = logging.WARNING
        elif status in ('ignored', 'idle', 'busy', 'confirmed', 'caught_up', 'synchronized'):
            level = logging.DEBUG
        # A logging failure must never stop dispatch. logging.handleError
        # would print a traceback and local paths to stderr.
        with suppress(OSError):
            self._logger.log(level, '%s %s', action, status)

    def _rotate(self, now, incoming):
        if not self.path.exists():
            return
        stat = self.path.lstat()
        if self.path.is_symlink() or not self.path.is_file():
            raise OSError('Unsafe log file')
        if stat.st_mode & 0o077:
            self.path.chmod(0o600)
        if not stat.st_size:
            return
        if stat.st_mtime // 86400 == now // 86400 and stat.st_size + incoming <= 10_000_000:
            return
        archive = self.directory / f'listener-{time.time_ns()}.log.gz'
        partial = self.directory / 'listener.partial'
        partial.unlink(missing_ok=True)
        with self.path.open('rb') as source, partial.open('xb') as raw:
            os.fchmod(raw.fileno(), 0o600)
            with gzip.GzipFile(fileobj=raw, mode='wb', compresslevel=1) as target:
                shutil.copyfileobj(source, target)
        os.utime(partial, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        partial.replace(archive)
        self.path.unlink()

    def emit(self, record):
        now = time.time()
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec='milliseconds')
        line = f'{stamp} {record.levelname} {record.getMessage()}\n'.encode()
        self.maintain(len(line))
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW
        with os.fdopen(os.open(self.path, flags, 0o600), 'ab') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(line)


def _duration(value):
    match = re.fullmatch(r'(\d+)([smhd])', value)
    if not match:
        raise argparse.ArgumentTypeError('Expected a duration like 30m, 1h or 2d')
    return int(match[1]) * {'s':1, 'm':60, 'h':3600, 'd':86400}[match[2]]


def add_log_options(parser):
    group = parser.add_argument_group('logs')
    group.add_argument("--follow", "-f", action="store_true", help="Wait for new log entries")
    group.add_argument('--lines', type=int, default=100, help='Last matching entries (default 100)')
    group.add_argument('--level', type=str.upper, choices=['DEBUG','INFO','WARNING','ERROR'])
    group.add_argument('--since', type=_duration, help='Recent interval, e.g. 15m, 1h or 2d')


def _matches(line, level, since):
    fields = line.split()
    if len(fields) != 4 or (level and fields[1] != level):
        return False
    if fields[2] not in _EVENTS or fields[3] not in _STATUSES:
        return False
    try:
        return datetime.fromisoformat(fields[0]).timestamp() >= since
    except ValueError:
        return False


async def show_logs(local, args):
    if args.lines < 0:
        raise ValueError('--lines must be nonnegative')
    directory = local / 'logs'
    if directory.is_symlink():
        raise ValueError('Unsafe log directory')
    since = time.time() - args.since if args.since is not None else 0
    active = directory / 'listener.log'
    history = deque(maxlen=args.lines)

    def matching(stream):
        return (line for line in stream if _matches(line, args.level, since))

    def open_active():
        try:
            fd = os.open(active, os.O_RDONLY | os.O_NOFOLLOW)
            return os.fdopen(fd, 'r', encoding='utf8', errors='replace')
        except FileNotFoundError:
            return None

    stream = open_active()
    try:
        if stream is not None:
            if args.lines:
                history.extend(matching(stream))
            else:
                stream.seek(0, os.SEEK_END)
        for path in sorted(directory.glob('listener-*.log.gz'), reverse=True):
            if len(history) == args.lines:
                break
            if path.is_symlink() or not path.is_file():
                continue
            try:
                with gzip.open(path, 'rt', encoding='utf8', errors='replace') as archive:
                    batch = deque(matching(archive), maxlen=args.lines - len(history))
                    history.extendleft(reversed(batch))
            except (FileNotFoundError, gzip.BadGzipFile, EOFError):
                continue
        for line in history:
            print(line, end='', flush=True)
        while args.follow:
            await asyncio.sleep(0.25)
            if stream is not None:
                # The open descriptor still contains the tail after rotation.
                for line in matching(stream):
                    print(line, end='', flush=True)
                try:
                    same_file = os.path.samefile(active, stream.fileno())
                except FileNotFoundError:
                    same_file = False
                if same_file:
                    continue
                stream.close()
            stream = open_active()
    finally:
        if stream is not None:
            stream.close()

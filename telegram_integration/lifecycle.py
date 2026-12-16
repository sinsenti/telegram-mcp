"""One detached session per state directory, with no login registration."""
import asyncio
import fcntl
import os
from pathlib import Path
import signal
import subprocess
from contextlib import contextmanager
import sys
from types import SimpleNamespace

from . import listener
from .reconnection import TelegramAuthorizationRequired


def _claim(file):
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextmanager
def _control(local):
    # Requests go to this session's FIFO, never to a potentially reused PID.
    path = local / 'listener.stop'
    path.unlink(missing_ok=True)
    os.mkfifo(path, 0o600)
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        yield fd
    finally:
        os.close(fd)


async def _stop(local, session):
    fd = os.open(local / 'listener.stop', os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, b'S')
    finally:
        os.close(fd)
    try:
        async with asyncio.timeout(30):
            while not _claim(session):
                await asyncio.sleep(.05)
    except TimeoutError:
        raise ValueError('Shutdown still pending. Check listener health.') from None


async def manage(local, mode, config, debug):
    # Serialize CLI operations through FIFO creation and restart handoff.
    # Only the session lock passes to the detached process.
    with (local / 'control.lock').open('a') as operations, (local / 'session.lock').open('a') as session:
        fcntl.flock(operations, fcntl.LOCK_EX)
        active = not _claim(session)
        if active and mode == 'start':
            return 'A listener already owns this state directory.'
        if not active:
            with (local / 'listener.lock').open('a') as worker:
                if not _claim(worker):
                    if mode == 'start':
                        return 'A listener already owns this state directory.'
                    raise ValueError('Stop the foreground listener in its terminal.')
            if mode == 'stop':
                return 'Listener already stopped.'
        if mode != 'stop':
            if not config.get('TELEGRAM_API_ID') or not config.get('TELEGRAM_API_HASH'):
                raise ValueError('Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env first.')
            if not (local / 'telegram.session').is_file():
                raise ValueError('Run telegram-codex login-qr first.')
            if not (local / 'state.sqlite').is_file():
                raise ValueError('Select a Telegram folder before starting the listener.')
        if active:
            await _stop(local, session)
            if mode == 'stop':
                return 'Listener stopped. Unfinished work will be reconciled on the next launch.'
        # Inherit the session lock across exec, so even simultaneous starts
        # can only launch a single process.
        with _control(local) as control:
            child = subprocess.Popen(
                [sys.executable, '-m', __name__, str(local), str(session.fileno()), str(control), str(int(debug))],
                env={**os.environ, 'TELEGRAM_API_ID': config['TELEGRAM_API_ID'],
                     'TELEGRAM_API_HASH': config['TELEGRAM_API_HASH']},
                start_new_session=True, pass_fds=(session.fileno(), control),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        return f'Listener process started (PID {child.pid}). Check health for readiness.'


async def serve(args, control):
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(listener.run(args))

    def shutdown():
        loop.remove_reader(control)
        if not task.cancelling():
            task.cancel()

    loop.add_reader(control, shutdown)
    loop.add_signal_handler(signal.SIGTERM, shutdown)
    try:
        await task
    except TelegramAuthorizationRequired:
        raise SystemExit(77) from None
    except asyncio.CancelledError:
        pass
    finally:
        loop.remove_reader(control)
        loop.remove_signal_handler(signal.SIGTERM)


if __name__ == '__main__':
    directory, lock_fd, control_fd, debug = sys.argv[1:]
    os.set_inheritable(int(lock_fd), False)
    os.set_inheritable(int(control_fd), False)
    options = SimpleNamespace(state_directory=Path(directory), folder_id=None,
                              sync_references=True, debug=bool(int(debug)))
    asyncio.run(serve(options, int(control_fd)))

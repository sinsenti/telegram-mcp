"""One detached session per state directory, with no login registration."""
import asyncio
import fcntl
import json
import os
from pathlib import Path
import select
import signal
import subprocess
from contextlib import contextmanager
import sys
import tempfile
import time
from types import SimpleNamespace

from . import listener
from .reconnection import TelegramAuthorizationRequired, TELEGRAM_HELP
from .health import STABLE_RUNTIME
from .alerts import CRASH_HELP, desktop_notice, watch_desktop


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
            _publish(local, 'running', 0)
            child = subprocess.Popen(
                [sys.executable, '-m', __name__, 'supervise', str(local), str(session.fileno()), str(control), str(int(debug))],
                env={**os.environ, 'TELEGRAM_API_ID': config['TELEGRAM_API_ID'],
                     'TELEGRAM_API_HASH': config['TELEGRAM_API_HASH'],
                     'TELEGRAM_LIVE_PREVIEW': config.get('TELEGRAM_LIVE_PREVIEW') or '1'},
                start_new_session=True, pass_fds=(session.fileno(), control),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        return f'Listener supervisor started (PID {child.pid}). Check health for readiness.'


async def serve(args, control):
    if select.select([control], [], [], 0)[0]:
        return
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
        raise SystemExit(os.EX_NOPERM) from None
    except asyncio.CancelledError:
        pass
    finally:
        loop.remove_reader(control)
        loop.remove_signal_handler(signal.SIGTERM)


async def run_worker(local, debug, stop):
    # EOF requests graceful shutdown even if the supervisor itself dies.
    reader, writer = os.pipe()
    try:
        try:
            child = await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'telegram_integration.lifecycle', 'listen',
                str(local), str(reader), str(int(debug)),
                start_new_session=True, pass_fds=(reader,),
            )
        finally:
            os.close(reader)
        shutdown = asyncio.create_task(stop.wait())
        exited = asyncio.create_task(child.wait())
        await asyncio.wait((shutdown, exited), return_when=asyncio.FIRST_COMPLETED)
        shutdown.cancel()
    finally:
        os.close(writer)
    return await exited


def _publish(local, state, failures):
    try:
        with tempfile.NamedTemporaryFile('w', dir=local, delete=False) as output:
            json.dump(dict(state=state, failures=failures, since=time.monotonic()), output)
        os.replace(output.name, local / 'supervisor.json')
    except OSError:
        pass  # Lost diagnostics must not stop recovery.


async def supervise(local, debug, control, *, worker=run_worker, clock=time.monotonic,
                    sleep=asyncio.sleep, notify=desktop_notice, poll=asyncio.sleep):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def shutdown():
        loop.remove_reader(control)
        stop.set()

    loop.add_reader(control, shutdown)
    loop.add_signal_handler(signal.SIGTERM, shutdown)
    desktop = asyncio.create_task(watch_desktop(local, notify, poll))
    try:
        failures = 0
        retry_seconds = 1
        while not stop.is_set() and not select.select([control], [], [], 0)[0]:
            started = clock()
            _publish(local, 'running', failures)
            try:
                code = await worker(local, debug, stop)
            except OSError:
                code = None  # Failure to launch also needs backoff.
            if stop.is_set():
                return
            if code == os.EX_NOPERM:
                await notify(TELEGRAM_HELP)
                return
            if clock() - started >= STABLE_RUNTIME:
                failures = 0
                retry_seconds = 1
            failures += 1
            _publish(local, 'crash_loop' if failures >= 3 else 'backoff', failures)
            if failures == 3:
                await notify(CRASH_HELP)
            delay = asyncio.create_task(sleep(retry_seconds))
            retry_seconds = min(300, 2 * retry_seconds)
            stopping = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait((delay, stopping), return_when=asyncio.FIRST_COMPLETED)
            finally:
                delay.cancel()
                stopping.cancel()
                await asyncio.gather(delay, stopping, return_exceptions=True)
    finally:
        loop.remove_reader(control)
        loop.remove_signal_handler(signal.SIGTERM)
        desktop.cancel()
        await asyncio.gather(desktop, return_exceptions=True)


if __name__ == '__main__':
    if sys.argv[1] == 'supervise':
        directory, lock_fd, control_fd, debug = sys.argv[2:]
        os.set_inheritable(int(lock_fd), False)
        os.set_inheritable(int(control_fd), False)
        asyncio.run(supervise(Path(directory), bool(int(debug)), int(control_fd)))
    else:
        directory, control_fd, debug = sys.argv[2:]
        os.set_inheritable(int(control_fd), False)
        options = SimpleNamespace(state_directory=Path(directory), folder_id=None,
                                  sync_references=True, debug=bool(int(debug)))
        asyncio.run(serve(options, int(control_fd)))

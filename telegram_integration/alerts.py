"""Private system notices. Only aggregate observations leave the listener."""
import asyncio
import json
import os
import subprocess
import uuid

from .health import CHECK_INTERVAL, read_health
from .authorization import setting, sign_in_required


def request_states(app):
    return dict(app.db.execute('SELECT sequence, status FROM trigger_requests'))


def recovery_notice(app, seconds, discovery, before, recovery):
    after = request_states(app)
    queued = sum(status == 'pending' for status in after.values())
    missed = recovered = 'unknown'
    if discovery.get('status') == 'caught_up':
        # Both history and replayed live events can win the same SQLite claim.
        # Live-only arrivals outside the page cannot be dated to the outage.
        missed = discovery['request_observations']
        if (discovery['possibly_more'] or discovery['uncertainties'] or discovery['held']
                or missed != discovery['new_requests']):
            missed = f'at least {missed} (incomplete)'
    if recovery.get('status') == 'recovered' or recovery.get('tasks'):
        recovered = sum(status != 'finished' and after.get(key) == 'finished'
                        for key, status in before.items())
    text = (f'Telegram reconnected after {round(seconds, 2):g}s. Missed requests found: {missed}. '
            f'Recovered: {recovered}. Queued: {queued}.')
    return text


def problems(required, workers, crashes=0):
    current = [required['codex']] if 'codex' in required else []
    for name in ('refresh', 'dispatch'):
        if name in workers:
            current.append(f'The {name} worker keeps failing. Check telegram-codex health and telegram-codex logs.')
    if crashes >= 3:
        current.append(CRASH_HELP)
    return current


async def watch_control(app, group, health):
    while True:
        await health.checked.wait()
        health.checked.clear()
        await notify_control(app, group, health)


async def notify_control(app, group, health, summary=None):
    key = f'control_notices:{group}'
    original = setting(app.db, key)
    state = json.loads(original or '{"active": [], "pending": {}}')
    pending = state['pending']
    workers = health.data['worker_attention'] if health else ()
    crashes = read_health(health.local)['crash_count'] if health else 0
    current = problems(sign_in_required(app.db), workers, crashes)
    for text in current:
        if text not in state['active']:
            pending[f'alert:{uuid.uuid4().hex}'] = text
    for identity, text in list(pending.items()):
        if identity.startswith('alert:') and text not in current:
            del pending[identity]
    state['active'] = current

    def save():
        with app.db:
            app.db.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', (key, json.dumps(state)))

    if summary:
        pending[f'outage:{uuid.uuid4().hex}'] = summary
    if json.dumps(state) != original:
        save()
    for identity, text in list(pending.items()):
        if not app.control.is_group(group):
            return
        try:
            async with asyncio.timeout(10):
                await app.control.send(text, operation_key=identity)
        except Exception:
            # Retry only under the journal's original identity after access checks.
            return
        del pending[identity]
        save()


CRASH_HELP = 'Listener crash loop detected. Check telegram-codex logs. Restarts back off automatically.'


async def desktop_notice(text):
    keys = ('PATH', 'DISPLAY', 'WAYLAND_DISPLAY', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'LANG')
    env = {key: os.environ[key] for key in keys if key in os.environ}
    try:
        result = await asyncio.to_thread(
            subprocess.run, ['notify-send', '--urgency=critical', 'Telegram Codex', text],
            timeout=3, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


async def watch_desktop(local, notify, poll):
    announced = set()
    while True:
        await poll(CHECK_INTERVAL)
        report = read_health(local)
        if report['listener'] != 'running' or report['snapshot'] != 'fresh':
            continue
        current = problems(report['sign_in_required'], report['worker_attention'])
        announced.intersection_update(current)
        for text in current:
            if text not in announced and await notify(text):
                announced.add(text)

"""Local listener: translate Telethon envelopes into the shared application seam."""
import argparse
from contextlib import nullcontext
import asyncio
import fcntl
import os
from pathlib import Path
from telethon import events, types
from .progress_client import TelegramClient
from .application import Application
from .catalog import CodexProjectCatalog
from .codex import CodexAppServer
from .diagnostics import Diagnostics
from .telegram import TelethonAdapter
from .reconnection import TelegramConnection, watch_connectivity, TelegramAuthorizationRequired, TELEGRAM_HELP
from .authorization import check_telegram
from .health import ListenerHealth
from . import alerts

async def deliver(application, event, account_id, kind='new_message'):
    message=event.message
    return await application.handle({'action':'telegram_event','kind':kind,
        'account_id':account_id,'group_id':event.chat_id,'message_id':message.id,
        'topic_id':TelethonAdapter.topic_id(message),'sender_id':message.sender_id,'text':message.raw_text or '',
        'created_at':message.date.isoformat() if getattr(message,'date',None) else None,
        'edited':bool(getattr(message,'edit_date',None)),
        'forwarded':bool(getattr(message,'fwd_from',None))})

async def listen(application, client, *, sync_references=True, health=None, diagnostics=None,
                 connection=None, sleep=asyncio.sleep):
    revoked = asyncio.Event()
    def record(action, outcome):
        if outcome.get('service') == 'telegram' and outcome.get('sign_in'):
            revoked.set()
        if diagnostics is not None:
            diagnostics.record(action, outcome)
    account=await application.telegram.self_id()
    ready=asyncio.Event()
    async def receive(event):
        await ready.wait()
        outcome=await deliver(application,event,account)
        record('new_message', outcome)
    async def edited(event):
        await ready.wait()
        outcome=await deliver(application,event,account,'edited_message')
        record('edited_message', outcome)
    async def mapping(update):
        if isinstance(update,(types.UpdateDialogFilter,types.UpdateDialogFilters)):
            await application.handle({'action':'folder_changed'})
        if isinstance(update,types.UpdateMessageID):
            await application.handle({'action':'telegram_send_ack','random_id':update.random_id,'message_id':update.id})
    client.add_event_handler(mapping,events.Raw())
    client.add_event_handler(receive,events.NewMessage())
    client.add_event_handler(edited,events.MessageEdited())
    async def catch_up(**options):
        outcome=await application.handle(dict(action='monitor_catch_up', **options))
        if health and outcome['status']=='caught_up':
            health.synced()
        return outcome
    startup_complete = asyncio.Event()
    async def dispatch(name):
        extra = name != 'dispatch'
        if not extra and not startup_complete.is_set():
            recovery = await application.handle({'action': 'recover'})
            record('recover', recovery)
            if control:
                summary = alerts.recovery_notice(application, seconds, discovery, before, recovery) if summarize else None
                await alerts.notify_control(application, control, health, summary)
            if revoked.is_set():
                return
            startup_complete.set()
        while True:
            if extra:
                with health.waiting_for_work(name) if health else nullcontext():
                    await startup_complete.wait()
                    await application.claims.active.wait()
            outcome=await application.handle({'action':'dispatch_pending'})
            record('dispatch_pending', outcome)
            if health: health.activity(name)
            await sleep(30 if outcome.get('service') == 'codex' else 0.25)
    async def refresh():
        while True:
            await sleep(30)
            refreshed = await application.handle({'action': 'monitor_refresh'})
            record('monitor_refresh', refreshed)
            success = refreshed['status'] == 'monitoring'
            if success:
                caught = await catch_up()
                record('monitor_catch_up', caught)
                success = caught['status'] == 'caught_up'
            if success and sync_references:
                references = await application.handle({'action': 'sync_references'})
                record('sync_references', references)
                success = references['status'] == 'synchronized'
            if health:
                health.activity('refresh', success=success)
    tasks = {}
    def restart(name):
        if name in tasks:
            kind = 'refresh' if name == 'refresh' else 'dispatch'
            record(f"{kind}_worker", {"status": "failed"})
            if kind == 'dispatch' and hasattr(application, 'monitoring'):
                application.monitoring.recovery_due = True
        tasks[name] = asyncio.create_task(refresh() if name == 'refresh' else dispatch(name))
        return tasks[name]

    try:
        outcome=await application.handle({'action':'monitor_enable'})
        record('monitor_enable', outcome)
        if outcome.get('service') == 'telegram' and outcome.get('sign_in'):
            raise TelegramAuthorizationRequired(TELEGRAM_HELP)
        if outcome.get('transient'): raise ConnectionError()
        if outcome['status']!='monitoring':
            raise ValueError('Monitoring activation failed; inspect status before retrying')
        control = outcome.get('control_group', {}).get('group_id')
        if control and connection:
            before = alerts.request_states(application)
        ready.set()
        await client.catch_up()
        if connection: connection.synchronized()
        seconds = connection.outage_seconds if connection else None
        summarize = control and seconds is not None and seconds > 120
        discovery = await catch_up(after_sequence=max(before, default=0)) if summarize else await catch_up()
        record('monitor_catch_up', discovery)
        if summarize:
            discovery['new_requests'] = len(alerts.request_states(application).keys() - before.keys())
        restart('dispatch')
        restart('refresh')
        claims = getattr(application,'claims',None)
        if claims:
            for index in range(1, claims.limit):
                restart(f'dispatch-{index}')
        if health:
            health.workers_started(application.codex, restart=restart, **tasks)
            if control:
                tasks['alerts'] = asyncio.create_task(alerts.watch_control(application, control, health))
        disconnected = asyncio.create_task(client.run_until_disconnected())
        expired = asyncio.create_task(revoked.wait())
        try:
            await asyncio.wait((disconnected, expired), return_when=asyncio.FIRST_COMPLETED)
            if revoked.is_set():
                raise TelegramAuthorizationRequired(TELEGRAM_HELP)
            await disconnected
        finally:
            disconnected.cancel()
            expired.cancel()
            await asyncio.gather(disconnected, expired, return_exceptions=True)
    finally:
        if health: health.workers_stopped()
        for task in tasks.values(): task.cancel()
        await asyncio.gather(*tasks.values(),return_exceptions=True)
        client.remove_event_handler(mapping)
        client.remove_event_handler(receive)
        client.remove_event_handler(edited)

async def run(args, *, connection=None):
    local=Path(args.state_directory).resolve()
    local.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (local/'listener.lock').open('w') as ownership:
        try:
            fcntl.flock(ownership,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('A listener already owns this state directory')
        health=ListenerHealth(local)
        diagnostics=Diagnostics(local, debug=getattr(args, 'debug', False))
        watchers=[asyncio.create_task(health.watch())]
        if connection is None:
            connection=TelegramConnection(lambda: TelegramClient(
                str(local/'telegram'),int(os.environ['TELEGRAM_API_ID']),os.environ['TELEGRAM_API_HASH'],
                auto_reconnect=False))
            watchers.append(asyncio.create_task(watch_connectivity(connection.network_restored)))
        async def serve(client):
            application=Application(local/'state.sqlite',local/'tasks',TelethonAdapter(client),CodexAppServer(),catalog=CodexProjectCatalog(), remote_approvals=True,
                                    live_preview=os.environ.get('TELEGRAM_LIVE_PREVIEW', '1') == '1')
            try:
                await check_telegram(application)
                if args.folder_id is not None:
                    result=await application.handle({'action':'configure','folder_id':args.folder_id})
                    if result.get('transient'): raise ConnectionError()
                    if result['status']!='configured': raise ValueError(result.get('reason','Folder setup failed'))
                await listen(application,client,sync_references=args.sync_references,connection=connection,health=health,diagnostics=diagnostics)
            finally:
                await application.close()
        try:
            await connection.run(serve, health)
        finally:
            for watcher in watchers: watcher.cancel()
            await asyncio.gather(*watchers,return_exceptions=True)

def main():
    parser=argparse.ArgumentParser(description='Enable local Telegram monitoring and execute fresh #codex requests')
    parser.add_argument('--state-directory',default='.local')
    parser.add_argument('--folder-id',type=int,help='Explicitly select the Telegram folder on initial setup')
    parser.add_argument('--sync-references',action='store_true',default=True,help=argparse.SUPPRESS)
    parser.add_argument('--no-sync-references',dest='sync_references',action='store_false',help='Disable periodic topic title and reference polling')
    parser.add_argument('--debug', action='store_true', help='Include debug events for this run')
    args=parser.parse_args()
    try: asyncio.run(run(args))
    except (ValueError,OSError,KeyError) as error: parser.exit(1,str(error)+'\n')

if __name__=='__main__': main()

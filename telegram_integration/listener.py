"""Local listener: translate Telethon envelopes into the shared application seam."""
import argparse
import asyncio
import fcntl
import os
from pathlib import Path
from telethon import TelegramClient, events, types
from .application import Application
from .catalog import CodexProjectCatalog
from .codex import CodexAppServer
from .diagnostics import Diagnostics
from .telegram import TelethonAdapter
from .health import ListenerHealth

async def deliver(application, event, account_id, kind='new_message'):
    message=event.message
    return await application.handle({'action':'telegram_event','kind':kind,
        'account_id':account_id,'group_id':event.chat_id,'message_id':message.id,
        'sender_id':message.sender_id,'text':message.raw_text or '',
        'created_at':message.date.isoformat() if getattr(message,'date',None) else None,
        'edited':bool(getattr(message,'edit_date',None)),
        'forwarded':bool(getattr(message,'fwd_from',None))})

async def listen(application, client, *, sync_references=True, health=None, diagnostics=None, sleep=asyncio.sleep):
    record = diagnostics.record if diagnostics is not None else lambda *_: None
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
    async def catch_up():
        outcome=await application.handle({'action':'monitor_catch_up'})
        if health and outcome['status']=='caught_up':
            health.synced()
        return outcome
    async def worker():
        while True:
            outcome=await application.handle({'action':'dispatch_pending'})
            record('dispatch_pending', outcome)
            if health: health.activity('dispatch')
            await sleep(0.25)
    async def refresh():
        while True:
            await sleep(30)
            record('monitor_refresh', await application.handle({'action':'monitor_refresh'}))
            record('monitor_catch_up', await catch_up())
            if sync_references:
                record('sync_references', await application.handle({'action':'sync_references'}))
            if health: health.activity('refresh')
    tasks = {}
    def restart(name):
        if name in tasks:
            record(f"{name}_worker", {"status": "failed"})
        tasks[name] = asyncio.create_task(worker() if name == 'dispatch' else refresh())
        return tasks[name]

    try:
        outcome=await application.handle({'action':'monitor_enable'})
        record('monitor_enable', outcome)
        if outcome['status']!='monitoring':
            raise ValueError('Monitoring activation failed; inspect status before retrying')
        ready.set()
        await client.catch_up()
        record('monitor_catch_up', await catch_up())
        record('recover', await application.handle({'action':'recover'}))
        restart('dispatch')
        restart('refresh')
        if health:
            health.workers_started(application.codex, restart=restart, **tasks)
        await client.run_until_disconnected()
    finally:
        if health: health.workers_stopped()
        for task in tasks.values(): task.cancel()
        await asyncio.gather(*tasks.values(),return_exceptions=True)
        client.remove_event_handler(mapping)
        client.remove_event_handler(receive)
        client.remove_event_handler(edited)

async def run(args):
    local=Path(args.state_directory).resolve()
    local.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (local/'listener.lock').open('w') as ownership:
        try:
            fcntl.flock(ownership,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('A listener already owns this state directory')
        client=TelegramClient(str(local/'telegram'),int(os.environ['TELEGRAM_API_ID']),os.environ['TELEGRAM_API_HASH'])
        health=ListenerHealth(local)
        watcher=asyncio.create_task(health.watch())
        application=None
        try:
            await client.connect()
            authorized=await client.is_user_authorized()
            health.connection(True,authorized)
            if not authorized:
                raise ValueError('Connect the Telegram account interactively before starting the listener')
            application=Application(local/'state.sqlite',local/'tasks',TelethonAdapter(client),CodexAppServer(),catalog=CodexProjectCatalog())
            if args.folder_id is not None:
                result=await application.handle({'action':'configure','folder_id':args.folder_id})
                if result['status']!='configured': raise ValueError(result.get('reason','Folder setup failed'))
            diagnostics = Diagnostics(local, debug=getattr(args, 'debug', False))
            await listen(application,client,sync_references=args.sync_references,health=health,diagnostics=diagnostics)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher,return_exceptions=True)
            if application: await application.close()
            await client.disconnect()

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

# Fresh-request monitoring

The local listener and manual transport call the same `Application.handle` boundary. The listener prevents a second listener from owning its state directory. Manual CLI/MCP applications and dispatch workers share [execution slots and resource claims](parallel-tasks.md). Independent tasks can run concurrently within the configured limit. See [the durable queue](queue.md) for snapshot, withdrawal and unresolved-execution behavior. Admission and observable status remain available during a Codex turn, and only the execution owner closes its Codex connections.

After connecting the existing Telegram account and selecting the intended folder, run `uv run --locked telegram-codex start` from the repository. You can close the terminal. The launch message confirms process creation only. Use `telegram-codex stop` to end the session or `telegram-codex restart` to stop and relaunch with the same state. Shutdown leaves queued requests and unresolved turns in place for recovery. If shutdown times out, check health before trying again. There is no automatic login startup.

For foreground operation or initial folder selection, use the existing listener entry point. End foreground operation with Ctrl+C in that terminal.

```sh
uv run --locked --env-file .env python -m telegram_integration.listener --state-directory .local --folder-id 8
```

Starting this command enables monitoring, writes readiness messages in newly enabled groups, and permits real Codex work from fresh requests. Do not start it merely to inspect configuration. By default the listener periodically synchronizes linked topic titles, reference messages and pins. Use `--no-sync-references` to disable periodic updates. The state directory must be the directory containing the authorized account's `telegram.session` and `state.sqlite`; selecting a different directory does not migrate them. Credentials come from `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`. No changes were made to the existing manual CLI setup/login flow.

## Application commands

- `monitor_enable` and `monitor_refresh`: refresh current folder membership; establish readiness for new/re-added groups. They perform Telegram writes.
- `monitor_status`: expose durable group readiness, request states/outcomes, discovery progress, and held uncertain echoes. It performs no remote operations.
- `telegram_event`: normalized original-new-message evidence, including connected account, actual author, actual group/message identity, text, edit and forwarding evidence. The listener alone translates envelopes; Application owns eligibility.
- `dispatch_pending`: execute the earliest pending request through the existing real-project topic workflow. A linked topic follows its chat; an unlinked topic creates its project chat.

Each activation records a Telegram message cutoff before sending readiness and advances the cutoff through the confirmed readiness message. Historical markers remain readable context, while only a fresh unedited, unforwarded message authored by the connected user can create work. Edits and historical observations never supply original posting evidence. Ordinary text remains context. Requests use topic context bounded by their trigger's message ID; later text and attachments are excluded. Execution rechecks that the trigger still exists and retains its marker.

Trigger identity and discovery progress commit in one SQLite transaction. Duplicate delivery across restart does not create another request. Discovery progress is application state, distinct from Telethon's own update cursor. NewMessage handlers are registered before readiness and `catch_up`; handlers admit work promptly while the worker executes separately.

Except for silent progress receipts, all integration-generated text/documents/references must pass through Application's generated-send wrapper. It persists a pending send before invoking Telegram, then records the successful message ID and confirmation in one transaction. RPC responses are parsed for the matching random-ID mapping because Telethon does not dispatch its own outgoing RPC results as ordinary updates. Sender identity and outgoing flags alone are insufficient because this integration uses the same account as the human. While a send is pending, fresh candidates wait with their original event evidence. After normal command completion, up to 100 held events are revisited in source order for groups with no unresolved sends. Confirmed generated identities are discarded, eligible human markers are admitted once through the same current-access/readiness/dedup policy, and ordinary context or edits never become tasks. This admission does not acquire execution ownership or close an active worker's connection. Listener dispatch ticks continue bounded draining, including known holds surviving restart. Status inspection remains local and does not drain holds. An uncertain send conservatively holds self-authored candidates for that group, preserving their envelopes in status instead of executing them. Ticket 14 must reconcile/release these held candidates and uncertain sends; this implementation deliberately never retries an uncertain send with a fresh identity.

Silent progress receipts have an independent nonblocking journal. Their initial text contains only the observed stage, queue position and duration. It cannot issue a command. The listener saves a random ID before submission, retries only a definitely unsubmitted or explicitly flood-rejected receipt under that identity and records a confirmed Telegram message ID before editing it. An unknown acknowledgment never triggers a replacement. Until a mapping arrives, matching replies to the exact source are excluded from task context. Results and follow-ups can proceed independently.

## Delivery limits and live acceptance

This ticket supplies the admission and basic worker foundation. Ticket 09 completes queue withdrawal/order/input lifecycle behavior; 10 supplies paginated application catch-up; 11–14 supply crash/task/action/report reconciliation and interruption. In particular a request left `running` at process exit is retained and does not restart automatically. Removing a group pauses pending requests and prevents further Telegram operations through current access checks; running-turn interruption is ticket 12. Offline edited history cannot prove that the original message had a marker and is conservatively excluded with a visible reason. Readiness with an uncertain response remains unresolved rather than being resent or resetting the activation cutoff silently.

No live activation, readiness message, or automatic turn was performed for ticket 08. The automated checks use real SQLite and task files with external Telegram/Codex substitutes, including admission during a deliberately blocked turn and a thin Telethon-envelope translation check. The real account's identity/update behavior and desktop-visible automatic continuation still need an explicitly approved live test. Proposed test: activate only the already selected folder/group, inspect its readiness message and durable cutoff, have the user post a new human-authored `#codex` in the approved existing linked topic, observe one continuation and source-specific report, then replay the same envelope locally to confirm no second turn. A connector must never post the human marker on the user's behalf to simulate eligibility.

## Current live check

The user has authorized these controlled integration tests without per-test approval prompts. A scoped listener using the existing account/folder/group has announced readiness at cutoff message 32, admitted no historical requests, and synchronized test-owned references. One genuine human-authored Telegram trigger is required to finish live update/identity/automatic-continuation acceptance. Do not manufacture it through the connector; use the actual Telegram client. Stop the controlled listener once that verification and duplicate-delivery check complete.

## Completed first live trigger

The [human-trigger live check](../.scratch/telegram-integration/monitoring-live-test.json) passed: source 35 followed readiness cutoff 32, ran once in the existing linked chat, interpreted its preserved context input, and delivered verified replies 36–37 in the source topic. Replaying the same event returned duplicate; dispatch remained idle. The controlled listener stopped after this verification. Ticket 08 is resolved; full queue, catch-up and uncertain-outcome recovery remain the subsequent tickets.

### Working alongside Codex Desktop

The listener launches its own `codex app-server --stdio` processes. Keep the CLI
available and signed in with the saved project registered. The window can be
closed. Reopening Desktop should show the same chat. A Telegram follow-up keeps
its task folder and uses a separate run.

Before starting, the listener checks history and chat metadata again.
This check cannot guarantee atomic exclusion across separate servers.
The oldest request waits if another process owns the chat. Desktop can
keep that ownership even after its turn finishes. In the
[Desktop test](reliability-acceptance.md#desktop-ui-and-queue-at-a92ecfc),
opening the chat just to view it also blocked the listener. Switching to
another chat did not immediately release it.

If progress stays at `Waiting for chat`, check Desktop for active work.
When it is safe to quit, fully quit Desktop and leave the listener running.
The pending request can proceed on the next dispatch. Avoid resubmitting
it. If the CLI disconnected after accepting work, inspect the original
chat and let recovery reconcile the saved identity before retrying.

### Progress in the source topic

A monitored request gets one silent reply with its queue position. The listener
edits that reply for verified stages and elapsed time from admission, including
time in the queue. An interruption request is provisional until the exact turn
is observed to stop. Answers, files and requests for attention arrive separately.

A lost send acknowledgment leaves the receipt awaiting its original Telegram
message ID. The listener never guesses an edit target or posts a replacement.
Transient edit failures can recover on the next minute or reconnect. Removing
the group retires its old receipts. Telegram phone notification behavior still
requires a device check.

### Codex commentary previews (#26)

By default, the silent receipt in a monitored project topic also shows the
latest completed, user-facing Codex commentary for that chat and turn.
**Anyone who can read the topic may see private project details**, including
paths, code or credentials mentioned in chat. There is no content redaction.
Set `TELEGRAM_LIVE_PREVIEW=0` in the launch environment or `.env` for stages
and elapsed time only. The listener, CLI and MCP server read this setting on
startup. Unset it or use `1` to enable.
This does not change accounts, group access or topic routing.

The listener does not change the prompt. It copies commentary as plain text,
including original languages, punctuation, indentation and literal Markdown.
It does not forward deltas, private reasoning, raw tools or protocol events,
or the structured final answer. A long preview ends with `…` to fit the
4,000 UTF-16 unit budget including the header; it never creates extra messages.
Codex may skip commentary or finish before a preview appears.

Previously every eligible item awaited Telegram inline. Now the first can wake
the receipt worker immediately; subsequent changes within five seconds of a
preview edit collapse to the latest state. This is a local pacing choice, not a
Telegram limit. It reduces RPC bursts and lets Codex completion and result files
proceed while a preview edit is slow. Stage transitions bypass batching, **not**
Telegram flood waits. Those suspend all progress RPCs until the saved deadline,
even after reconnect or restart. If Telegram explicitly rejects the first send
with a flood wait, the listener can retry it with the original random ID after
the wait. A timeout is not proof of rejection and never enables a resend.
Results use separate sends and remain subject
to Telegram's own limits. The worker retries on refresh, not at a guaranteed time.

This is a persistent message, not a live draft. Terminal edits remove the line
when possible. Deletion retires the receipt; access loss may leave its last text
visible. A reconnect in the same dispatch can show the latest commentary; a new
process does not replay commentary. Receipt IDs are excluded from captured task
context, not from Telegram history or Codex's own conversation. See the
[provider checks and phone checklist](research/live-text-preview.md).

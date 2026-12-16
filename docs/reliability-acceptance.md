# Listener reliability acceptance

[Issue #54](https://github.com/sinsenti/telegram-mcp/issues/54) covers the
manually started listener. The agreed verification round is complete.
The observations below are chronological. Earlier gaps describe the
build under test at that point. See the [Desktop guidance](monitoring.md#working-alongside-codex-desktop)
and the [private control check](#private-control-notices-at-a92ecfc).

- Suspend was simulated by agreement. No Ubuntu login test was performed.
- Live sign-in expiry and folder revocation are deferred to
  [#56](https://github.com/sinsenti/telegram-mcp/issues/56) and
  [#57](https://github.com/sinsenti/telegram-mcp/issues/57).
- The locked phone received zero alerts. Bot delivery is deferred to
  [#55](https://github.com/sinsenti/telegram-mcp/issues/55).
- Scripted offline completion verifies delivery after reconnect. It
  does not establish that a remote model continues while offline.

**Steering is deferred.** The
[baseline](https://github.com/sinsenti/telegram-mcp/issues/25#issuecomment-7749836424)
duplicated an instruction on replay. The listener does not advertise or
dispatch `#steer`.

## Isolated observations at `42e9558`

These checks excluded live Telegram, the production listener, Desktop,
host connectivity, device alerts and Ubuntu login.
All 383 tests passed with the project's Python environment and
`PYTHONPATH=.:tests python -m unittest discover -s tests -v`
(228 tests at baseline `7cce25b`). The table compares behaviors across
different suites and fault injections. IDs are synthetic and local to each
row. Deliveries count distinct result messages, excluding progress and
alerts. A dash means not measured or inapplicable. Recovery needed no
owner command unless indicated. The harness restored failed dependencies
and reconstructed application state where noted.

| Fault and evidence | Baseline | Observed outcome and owner guidance | Turns / deliveries |
| --- | --- | --- | --- |
| Dispatch exits during read of 101, `test_worker_recovery` | Dispatch stayed down | Health showed exited dispatch and active refresh. Replacement finished 101. A separate stall waited for cleanup. | 1 / — |
| Refresh exits then stalls during 101, same module | Refresh stayed down | Health identified refresh while dispatch showed an active turn. Discovery resumed with 102 pending and 101 still running. | 1 started / — |
| Repeated failed connections, `test_reconnection` | SDK gave up after five outer attempts | Listener tolerated 15 failures with a single owner and waits capped at 1,200 simulated seconds. Duplicate connectivity signals woke one retry. | — / — |
| History unavailable, disposable probe | Original 101 ran once, offline edit 102 excluded | After 40 failed catch-ups and reconstruction, only 101 finished. | 1 / 2 |
| Trigger unreadable after admission, disposable probe | Blocked indefinitely | 101 stayed pending with no turn. Restored read after reconstruction finished it. In `test_monitoring`, a deleted trigger cancelled and replay of the unavailable one was a duplicate. | 1 / 2 |
| Active turn surviving restart, `test_known_recovery` | Needed explicit recovery to release queue | Startup and two refreshes observed the same turn three times. On completion 102 followed 101 in the same chat and folder. | 2 / 4 |
| Access check unavailable after execution, disposable probe | Recovery delivered saved result | 101 blocked with zero sends. Restoring access and reconstructing delivered text and document once across two recovery cycles. | 1 / 2 |
| Lost text or upload acknowledgment for 42, `test_report_recovery` | Stable send identities | Repeated report reconciliation after restart finished both cases without duplicate remote results. | 1 / 2 per case |
| Progress 501 deleted or acknowledgment lost, `test_progress` | No receipt check | One receipt sent in each case. Original results survived restart without a replacement receipt. | 1 / 2 per case |

The three disposable probes used the `test_monitoring` application fixture
with temporary SQLite and task folders. They raised a connection error
during history, trigger or folder reads respectively. After reopening the
same state, the history case returned original 101 and edited 102. All
three ran two cycles of recovery, refresh and dispatch. The adapters counted
text and document sends only.

### Process and authorization evidence

- `test_lifecycle` closed a real pseudo-terminal after launch with offline
  adapters. A second start reported an existing owner. Killing the listener
  led to reconciliation of the one accepted turn for 101. Restart preserved
  the sequence and binding with 102 pending. Stop during backoff prevented
  relaunch. Controlled crash waits were 1, 2, 4 and 8 seconds, then 1 after
  a stable interval. No final delivery was measured in the active stop case.
- `test_health` distinguished stale, stopped, stalled and active states.
  A stopped health read left frozen delivery untouched. `test_diagnostics`
  checked private rotated archives, pruning, filtered output and exclusion
  of sensitive fields at debug level. Notification sinks were simulated.
- `test_authorization` verified sign-in guidance, a preserved queue and
  rejection of changed identities. An expired session still needs interactive
  sign-in. These were controlled authorization responses.
- A separate **installed Codex CLI 0.177.4** probe used the default
  `CodexAppServer` stdio command, temporary empty `HOME` and `CODEX_HOME`,
  a clean environment and a process filter denying socket creation and
  connections. The CLI warned that temporary home prevented helper aliases.
  Account lookup reported signed out. Chat creation succeeded. Terminating
  only that idle child before its first turn made the retained connection
  report disconnection and advise inspecting the outcome before retrying,
  consistent with baseline (0 turns, 0 deliveries). No model ran.
  `test_desktop` exercised loss **after** acceptance and competing starts
  with substitutes only. The later CLI probes below cover active server loss.

## Original coordinated live checklist

This is the original test plan. The observations below record which
steps used live devices and which used controlled substitutes.

Use an owner-approved window, isolated listener state, an authorized test
account, disposable project, two test topics and an owner-only Codex Control
group. Keep other work out of the selected folder. Start each case with a
unique harmless request and record the queue and health before and after.
Use a fresh row for each variant. Keep the local identity mapping private.
If an outcome is uncertain, inspect the original chat and sends before any
retry. Do not repeat work just to obtain a missing observation.

- [ ] Start manually, close terminal, start again, inspect local health
  and logs, restart while busy, then stop during backoff. Verify one owner,
  preserved queue and no relaunch. Lose dispatch and refresh separately
  while connected. Check that long work survives and discovery resumes.
- [ ] Cross short (under two minutes) and prolonged (over two minutes)
  outages with each boundary before admission, after admission before
  dispatch, during execution and during delivery. Include an ambiguous
  acknowledgment. Compare a pristine request, an edit adding the marker,
  a removed marker and deletion. Repeat across sleep and wake. Check
  deduplication, prompt reconnect, access checks and one private recovery
  summary only for the longer outage.
- [ ] Expire each test authorization separately. Inspect sign-in guidance
  and pending order, then restore the same identity. Remove the test group
  while queued, running and recovering. Verify no further reads or replies,
  interruption of owned work and no automatic revival after re-adding.
- [ ] Compare Desktop never opened, window closed, quit idle and quit
  mid-turn. Reopen and continue the same chat. Start competing Desktop
  work in that chat. Separately terminate only the isolated active CLI
  server and check exact-turn reconciliation or visible uncertainty.
- [ ] During a turn check owner and non-owner commands, topic status,
  project queue and private global queue. Try a wrong-topic selection and
  one past ten minutes. Catch up cancel and retry commands older than five
  minutes. Confirm only the original target. Check pending and active
  cancellation, preserved inputs on retry and delivery-only recovery.
- [ ] Watch one receipt through a minute tick, reconnect and completion.
  Delete another receipt. Count separate result replies and files. With
  the phone locked, record visible posts and actual push alerts separately
  for admission, edits, completion, failure and intervention. Record mute
  and OS notification settings. Check the local alert separately when
  Telegram is unavailable. Leave unobserved alerts unknown.
- [ ] Only if steering is later enabled, verify one consumed instruction
  on the owned turn, rejection of wrong and stale targets, completion races
  and lost acknowledgment with restart readback and no replay.

| Build and case | Request / chat / turn aliases | Turn count | Text / files / receipts / alerts | Observed state and guidance | Phone pushes | Manual action and limitations |
| --- | --- | --- | --- | --- | --- | --- |
| Pending live run | — | — | — | — | — | — |

## Post-review verification

All 402 offline tests passed at `be8dea8` after the #27 review fixes.
The three isolated probes above reproduced the results from `42e9558`.
During the outages, history discovery left dispatch idle, the unreadable
trigger stayed pending and delivery stopped after one turn with no sends.
After reconstruction and two recovery cycles, each case finished only
request 101 with one turn, one text reply and one document. The edited
request 102 stayed excluded in the history case. The live checklist and
#54 remain open.

## Read-only Telegram checks at `66451f1`

The normal listener was stopped. Telethon's `get_me` matched the saved
owner. The selected group G1 was private with topics enabled.
`CodexAppServer.account_identity` returned an identity. No Codex Control
group was designated. Both checks used `TelegramConnection` and the live
Telegram endpoint. Each had zero turns, zero deliveries and no posts.

| Case | Intervention | Observed recovery |
| --- | --- | --- |
| Short disconnect | Explicitly disconnected only the test client. | Reconnected and verified G1 again after 2.09 s. |
| Prolonged disconnect | Injected test-client `connect()` failures at 1.0, 3.1, 7.1, 15.1, 31.2 and 63.2 s, then injected `network_restored` at 122.1 s. | Verified G1 again at 122.85 s, 0.75 s after the signal. |

Neither case needed owner recovery. Host networking was unchanged. These
checks leave real network outages, sleep and wake, task recovery, live
commands, recovery summaries and phone alerts unverified.

## Isolated active CLI baseline at `66451f1`

These observations describe the adapter before the competing-writer fix.
The adapter launched native Codex CLI 0.177.4 directly with
`app-server --stdio`, disposable home directories and no credentials.
Landlock and seccomp restricted networking to a loopback provider stub
that held the Responses request open. The CLI warned that temporary home
prevented helper aliases. Each trial started with request R1 in chat C1,
acceptance of turn T1, a matching `inProgress` event and one provider POST.

- **Active CLI loss, one trial.** The harness sent SIGKILL to its own
  server during T1. The adapter reported disconnection and advised
  inspection before retry. Two fresh reads and lookup by request ID
  reported T1 as interrupted. Those reads alone cannot establish that
  the turn ended, as the competing starts demonstrated.
- **Competing starts, three trials.** Two adapters shared a temporary
  `CODEX_HOME` per trial. A fresh server reported C1 as `notLoaded` and
  T1 as interrupted while the owner was alive. The CLI rejected R2 at
  `thread/resume` because C1 already had an active writer. The adapter
  returned `Blocked` before its busy checks or a second `turn/start`.
  In two trials the owner then confirmed T1 was still `inProgress` with
  the POST open. After the harness killed the owner, two fresh reads
  and request lookup again reported T1 as interrupted in each trial.

Every trial ended with only T1 in history, one POST and zero deliveries.
There was no retry or manual recovery. Inspect the owning chat before
retrying when the writer's state is uncertain. These probes excluded
model execution, listener queue recovery, Desktop and Telegram delivery.

## Isolated CLI checks after the writer fix at `6d5e16e`

With native Codex CLI 0.177.4 and a temporary loopback model stub,
each trial recorded one accepted turn T1, one provider POST and zero
deliveries. The owning server reported T1 as `inProgress` while a fresh
adapter reported `unknown`. A competing start returned `ChatBusy`.

- After the harness killed the owner, fresh lookups by turn ID and
  request ID both returned `unknown`. Inspect the chat before retrying.
- After the owner interrupted T1 by its exact ID, both fresh lookups
  returned `interrupted` with recorded `completedAt` and `durationMs`.

The writer error wording and interruption timing fields may vary by CLI
version. Recheck both on upgrade. Desktop and Telegram acceptance remain
open under #54.

## Two-topic Telegram check at `f02bc04`

The regular listener and supervisor stayed stopped. An isolated application
used temporary SQLite state, two new topics in a verified owner-only forum,
real Telegram messages and a scripted Codex adapter. The harness read back
the test inputs and passed them to the normal event handler. It routed
readiness into topic A and disabled topic renaming and pinning. This run
did not test automatic event pickup or execute a model.

- **A, request R1 and turn T1.** Delivering the same observation twice
  produced one admission, one duplicate and one scripted turn. One silent
  receipt was edited six times, including commentary, an elapsed update at
  66 seconds, delivery and completion at 76 seconds. One separate text
  reply and one Markdown document both referenced R1. The downloaded file
  matched the original bytes.
- **B, two commands during T1.** Topic status showed no work in B.
  The global queue command returned private control group guidance without
  cross-project details. Neither command started a turn.
- **B, two simulated notices.** The harness sent separate failure and
  attention examples through the Telegram adapter. These exercised delivery
  only. Telegram returned both notices and both result messages as non-silent.

**Phone result — zero alerts.** The owner observed no lock-screen alerts,
sounds or vibrations during the test. Telegram readback marked the receipt,
completion, file and both notices as outgoing from the connected owner.
Only the receipt had the silent flag. The four non-silent messages reached
the topics without alerting the phone. Same-account delivery is a likely
explanation. Device and chat settings were not independently checked, and
there was no incoming-message control. Do not rely on this route for alerts.

The harness edited its three test inputs to remove command markers and
verified that none remained active. A three-second Telegram rate limit
during the subsequent privacy check delayed readback. A later read verified
both topics without resending anything. No queue intervention was needed.

## Connectivity and worker checks at `a787768`

The regular listener and supervisor stayed stopped. The connected checks
used the original account in read-only mode. No turns, posts, files or
alerts were requested. The normal queue was not opened for writing.

- **TCP loss.** Aborting only the live test client's TCP transport caused
  the reconnect loop to open a new connection. It reverified the owner,
  selected folder and private forum 1.89 seconds after disconnect.
- **Worker loss.** With a live Telegram connection and disposable state,
  the test cancelled dispatch at 3.8 seconds and refresh at 62.9 seconds.
  The health loop detected each exit and replaced the affected worker at
  the next 60-second check. Dispatch resumed by 61.9 seconds. Refresh
  completed a fresh catch-up by 152.6 seconds. Each unaffected worker
  remained alive. The harness suppressed readiness posts and live events,
  fetched history but discarded all observations, and executed no work.
  Neither worker needed manual recovery.

### Simulated suspend only

The laptop stayed awake. Three offline runs advanced the test clock
and delayed scheduling during a scripted turn. Each recovered R2 while
R1 was active, rejected replays of both requests and excluded an offline
edit R3 that added the marker. Each finished R1 then R2 in one chat,
with two turns, two text replies and two files. No intervention was needed.

A 60-second gap left both workers healthy. After a 300-second gap, running
the health check before refresh briefly marked refresh stalled, then
exited with attention, before automatic replacement. Running refresh first
avoided the warning. Both workers ended active in all three trials. These
runs do not establish OS wake behavior or live notification delivery.

### CLI baseline with Orca running

With Orca running, the installed CLI 0.177.4 used a disposable home
and a loopback provider. A fresh CLI process resumed C1 with the first
answer in the second input. A separate history read confirmed T1 and T2
completed once each. Two provider requests, zero Telegram deliveries.
The recorder counted Orca processes. It did not establish that a separate
Codex Desktop application was open.

### Detached launcher exit at `3b5a6bf`

In a disposable workspace with offline Telegram and Codex adapters, the
launcher exited normally while R1 was active. A second start reported
existing ownership. The original supervisor and worker retained their
process IDs and start times through completion. The fixture recorded one
turn, one text result and one document plus a separate readiness notice.
Health recorded zero crashes. The test stopped the temporary listener
and verified disconnection. This exercised launcher exit only.

### Short host Wi-Fi outage at `a787768`

The owner toggled Wi-Fi while a standalone recorder used the project's
Telegram reconnect loop and NetworkManager watcher. The laptop stayed
awake. The recorder polled identity every eight seconds with a nine-second
timeout. The regular listener stayed stopped.

- The radio was observed disabled for 50.80 seconds. The identity probe
  timed out 10.37 seconds after the first disabled sample. Three reconnect
  attempts failed before the fourth succeeded.
- The fourth attempt started 1.65 seconds after the radio was enabled.
  Two recovery callbacks arrived during that attempt. Neither started
  another connection. Authentication succeeded 0.89 seconds after the
  callbacks. The original owner, selected folder and private forum were
  verified after 1.26 seconds, or 4.50 seconds after radio enablement.
- The reconnect loop measured 44.93 seconds from detected disconnect to
  verified access. Identity checks continued successfully for another
  five minutes. No manual restart or sign-in was required.

This read-only run had zero turns and zero deliveries. It did not measure
production disconnect detection, wake from an idle backoff, queued work,
interrupted delivery or an outage longer than two minutes.

### Desktop window close and reopen at `e919049`

Ubuntu registered the Codex URL handler under the ChatGPT launcher. The
window's process ran the bundled Codex executable separately from Orca.
With T1 in progress, the window was closed through the window manager.
It disappeared from the window list while the desktop process and its
Codex child stayed alive. The independent CLI completed T1 while the
window was absent. Launching the app again restored the window in the
same process before T2 started.

A fresh CLI process resumed the same disposable chat C1. The second input
included the first answer, and a final history read verified both turns
completed exactly once. Two loopback provider requests, zero Telegram
deliveries, no retry. This verified window closure only. A full app quit
and visibility of the chat in the Desktop UI remain unverified.

### Full Desktop exit and cold CLI start at `a44d369`

Both runs used native CLI 0.177.4, temporary homes and a loopback model
stub. The session running the tests was independent of Desktop. Window
and process checks tracked the ChatGPT launcher and its bundled Codex
processes separately from Orca.

| Case | Observations | Counts per run |
| --- | --- | --- |
| Quit during T1 | The desktop app and both original Codex children exited before T1 completed. T1 finished while Desktop was absent. Desktop reopened with a new process before T2 began. | 2 turns, 2 provider requests, 0 Telegram deliveries |
| Quit while idle | The app and its Codex children exited before C1 was created. T1 and T2 completed with Desktop closed. Desktop was reopened afterward. | 2 turns, 2 provider requests, 0 Telegram deliveries |

In each case a fresh CLI process resumed C1 with the first answer present
in T2's input. An independent history read confirmed both turns completed
exactly once without a retry. The tests did not use a never-launched
desktop login session, open the disposable chat in the UI or run a real
model. They establish CLI continuity across an actual app quit.

### Live Telegram controls and offline completion at `a44d369`

The regular listener stayed stopped. The harness read the owner's test
messages back from two private topics and passed them to the application
in a disposable workspace. It used scripted turns and selected only each
fresh request as model input. These runs verified Telegram transport and
application behavior, without testing automatic event pickup or a live model.

| Case | Observations | Scripted turns / text replies / files |
| --- | --- | --- |
| Queued cancellation | A direct #cancel reply withdrew the pending request before dispatch. | 0 / 1 / 0 |
| Active cancellation | A direct #cancel targeted the exact active turn once. The request stayed running until interruption was confirmed. A partial draft survived. | 1 / 2 / 0 |
| Explicit retry | After a planned block, #retry preserved the original request, chat, input bytes, task folder and prior result. The second run used a new client request ID. | 2 / 3 / 1 |
| Test-client disconnect | The Telegram client disconnected during execution. The result was saved offline. Delivery paused in reporting. Reconnect reverified access after 2.28 seconds. Two recovery passes finished the same request without repeating any sends. | 1 / 1 / 1 |

The first three cases suppressed progress and readiness messages. Readback
verified the replies in their source topics, and the harness archived all
six input messages and checked that no active markers remained. The last
case had one finalized receipt and a byte-for-byte match on the document.

A separate host Wi-Fi attempt expired without a radio change. The first
scripted fixture also omitted required evidence for a prior attachment,
so the application blocked that result. The corrected fixture isolated
the fresh input for the successful run below.
Live sign-in expiry and folder revocation are deferred to #56 and #57.

### Host Wi-Fi loss during execution at `4bd42f7`

With the regular listener stopped, the owner disabled Wi-Fi during a
scripted turn in an isolated queue using real Telegram. The turn returned
5.02 seconds later while the radio was off. Reporting blocked and the
application saved one result. No manual restart or retry was needed.

The first network restoration callback arrived 67.96 seconds after the
recorder observed Wi-Fi off. Two callbacks fired. The test reverified
private access 3.39 seconds after the first callback and finalized the
receipt after 7.85 seconds. Both recovery passes reported completion.
Telegram readback confirmed one finalized receipt, one result reply and
one byte-for-byte matching document from one execution. This verifies
delivery after offline completion. A live model provider was outside
the test.

### Concurrent writers at `1881d36`

Two native Codex CLI 0.177.4 processes shared a disposable home and
chat C1 with a loopback provider. During T1, both competing attempts
returned `ChatBusy` with only the original provider request outstanding.
After release, the same client request ID completed T2 with T1's answer
in context.

Two application trials also held T1 open while a synthetic Telegram
request R301 waited. R301 remained pending across application restart and
recovery. No result went out while busy. After release the next dispatch
finished T2 and another dispatch was idle. Fresh history contained only
T1 and T2, both complete, with two provider requests. The instrumented
trial recorded one readiness message, one result and one document through
a fake Telegram adapter. No owner intervention was needed. This exercised
real CLI writer contention with simulated account and catalog data.
Concurrent input from the Desktop UI remains unverified.

### Interrupted Telegram delivery at `1881d36`

In a private test topic R1 produced one scripted turn. The Telegram
adapter recorded the result text's message ID before the harness dropped
the return value and disconnected the test client. Reporting blocked with
one saved result. The harness rejected connection attempts for over two
minutes while host networking stayed up. The retry loop reverified access
after 128.05 seconds. Recovery uploaded the missing document and finalized
the original receipt. A second recovery pass left Telegram readback at
one text, one byte-for-byte matching file and one finished receipt.
No manual retry was needed. This case had a durable acknowledgment.
The harness did not route a recovery summary to a private control group.

### Missed messages and confirmation deadlines at `1881d36`

The harness closed the disposable application after activation and posted
four owner messages in test topic B. It disconnected the Telegram client,
reconnected and reopened the same state. Live Telegram history returned
the original request R1, a message edited to add a marker, a request
edited to remove its marker and a cancellation targeting R1. Catch-up
admitted only R1. The next pass admitted nothing.

The harness advanced the command freshness clock by 320 seconds, so the
cancellation required confirmation. A real numeric reply after a simulated
605 seconds left R1 pending. Another reply to that prompt after monitoring
restarted also had no effect. A fresh direct cancellation delivered twice
cancelled R1 once. Readback verified the prompt and cancellation reply.
There were zero turns and zero files. The harness removed command markers
from all seven inputs and verified the edits.

An earlier harness run stopped at a Telegram rate limit and archived its
two inputs. The successful run honored waits of six and three seconds.
The timing offsets were isolated to command handling. This run exercised
live history and handler delivery, without automatic event pickup.

### Missing send acknowledgment at `1881d36`

For a separate R2 the test suppressed the adapter's acknowledgment
observer and withheld the successful text response. The client
disconnected. Reporting blocked after one scripted turn and one saved
result. After 1.98 seconds the test reverified private access. Replay
used the original random ID. Two recovery passes finished with one
result text, one verified document and one finalized receipt on Telegram.
No owner retry was needed. This observation covers a short replay window
for text only. It establishes no general server deduplication guarantee.

### Deleted receipt at `1881d36`

The harness verified that R3's silent running receipt belonged to the
test request, deleted that receipt and disconnected the client. A single
scripted turn saved its result. On reconnect the application retired the
missing receipt. After two recovery passes Telegram contained exactly
one result reply and one matching document for R3, with no replacement
receipt. No manual recovery was needed.

### Verification status at `1881d36`

All 405 automated tests passed with the project environment and
`PYTHONPATH=.:tests python -m unittest discover -s tests -v`.
The regular listener stayed stopped. The live checks used disposable
state. Gaps include prolonged host network loss, live private control
summary delivery, a Desktop session never launched since login and
concurrent Desktop UI input. Suspend was intentionally simulated.
Sign-in expiry and folder revocation remain separate follow-ups.

### Ten-minute host Wi-Fi outage at `c1f45f4`

The owner disabled Wi-Fi for 610.9 seconds during a scripted turn in a
private test topic. R1 produced a result 5.02 seconds into the outage.
Reporting blocked with one saved result. The connection loop measured
597.84 seconds from detecting disconnection to reverifying access.
The radio measurement includes the time before detection.

Two network restoration callbacks arrived 8.77 seconds after Wi-Fi was
enabled. From the first callback, access was reverified in 1.30 seconds,
the text sent in 4.80 seconds, the document sent in 6.94 seconds and
the receipt finalized in 7.59 seconds (16.36 seconds after Wi-Fi was
enabled). Two recovery passes left one execution, one result reply, one
byte-verified file and one finished receipt. No manual restart or retry
was needed. This covers prolonged host loss during scripted execution
and pending delivery. Live model continuity and private control summary
delivery were outside this run. The regular listener stayed stopped.

### Desktop UI and queue at `a92ecfc`

A new virtual display, session bus and disposable home started without
Desktop. The CLI completed T1 and T2 on C1 against a loopback provider.
The first launch of the actual Desktop application in that profile
showed both turns. The test used neither a new Ubuntu login nor the
owner's usual Desktop profile.

After restarting the isolated display, a Desktop prompt started T3 on
C1. A synthetic Telegram request R301 waited. Two dispatches, separated
by application restart and recovery, reported busy with only one provider
request in flight. Desktop displayed its answer. Six further dispatches
over about 16 seconds still found an active writer, including after
switching to a new chat. Fully quitting this test Desktop released C1.
The next dispatch completed T4 using T3's answer in its input. The fake
Telegram adapter recorded one readiness message, one result reply and one
document. The provider saw two requests during this stage. Independent
history showed four completed turns total. No task retry was needed.

Reopening C1 in Desktop showed the queued result. Viewing alone again
prevented a second client from resuming C1, despite all four turns being
complete. After quitting the isolated Desktop, resume succeeded with no
further turns. The owner's regular Desktop stayed open. A separate
bundled-server versus standalone CLI trial also queued and released a
synthetic request once. Both binaries reported version 0.177.4.

### Private control notices at `a92ecfc`

The owner approved a dedicated private group. The adapter verified the
owner was its only member. The new group joined the selected folder
alongside the original project forum. The regular configuration persisted
the control designation. Its listener stayed stopped.

An isolated application limited to the control group used live Telegram
transport with controlled listener sessions. It sent one readiness notice.
The first harness ended its session before the notification worker could
finish. The second waited for dispatch on each connection. At an injected
120 seconds there was no summary. After disconnecting the Telegram client
and reconnecting for real, the harness supplied the measured 122.76 seconds
to the listener. It sent one aggregate summary with zero missed, recovered
and queued requests. Two further one-second cycles sent nothing. Readback
matched both message IDs and texts. No task ran. A six-second Telegram
rate limit delayed one membership check. No manual resend was needed.

The notices confirm Telegram delivery only. The regular listener has its
own readiness state and can announce the group on first activation.
All 24 focused tests in `test_control_group`, `test_alerts` and
`test_desktop` passed. No implementation code changed after the full
405-test run.

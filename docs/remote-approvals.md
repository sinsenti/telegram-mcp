# One-time command review ([#29](https://github.com/sinsenti/telegram-mcp/issues/29))

## Requirements and acceptance checks

* Review only an owned project turn with an exact thread, turn, request, item and project root. Show the complete command and project in verified Codex Control. Preserve arbitrary command text, arguments, Unicode project names and working directories within the Telegram message budget. Withhold reasons, parsed hints, credentials, extra grants and unknown prompts. Verify with safe and adversarial inputs through the review interface.
* A fresh owner message containing exactly `#approve <id>` or `#reject <id>` decides once. Recheck the original message, account, private sole membership, folder access, project and active task. Exercise listener delivery through Application with offline Telegram, including edits, forwards, catch-up, duplicate, stale and wrong-scope events. Exclude both sides from task context, durable retries and diagnostics.
* Keep each review open while its exact Codex request is live. Invalidate on cancellation, completion, resolution, access loss, disconnect and restart. Exercise long waits and racing events. Never recover a pending decision.
* With scripted stdio through CodexAppServer.run, check exact JSON responses, concurrent progress, independent final results and safe blocking without review support. Never enable session grants, policy changes or permission overrides.

## Phone workflow

Configure the designated private owner-only Codex Control group as described in the [README](../README.md). Only the listener that owns the running turn can open a review. A manual CLI invocation, an unassigned test workspace or a chat identified only by its legacy directory cannot do this.

Look for a `#permission` message in Control. Check the project name, exact working directory and command. Send one of the two lines shown in the message as a new plain-text message. The verb accepts any capitalization and extra spaces. Copy the ID exactly. No reply threading is required. Each ID is random and single-use. The listener ignores invalid commands and decisions for closed requests. A fast reply can arrive before Telegram acknowledges delivery, but the decision waits for confirmation and a fresh read of both messages. An edit observed during verification invalidates the review even if the listener already read the original message. Unconfirmed Control sends with different recorded content do not block a decision. A possible generated echo is still ignored. The project topic receives progress and its own final reply as usual.

There is no listener-imposed approval deadline. You can decide hours later if the same Codex request is still open and access checks pass. The normal turn idle timer pauses while any review is pending and restarts after the last review ends. Codex can still withdraw a request. Cancellation, completion, lost access, disconnect or restart invalidate the ID. Removing Control ends outstanding reviews even if membership is restored immediately. Removing a project group pauses its task and requests interruption of the owned turn. If Codex disconnects before acknowledging that request, the interruption remains unresolved. A pending turn can keep later tasks queued until you decide or the request ends.

Rejection normally declines the command so Codex can continue. If only cancellation is offered for refusal, the turn stops. Failed verification cancels the command and may leave an uncertain task for [reconciliation](codex-recovery.md). Old Telegram messages can remain visible after the request ends. Their IDs cannot be restored.

## Display and access limits

The listener accepts command reviews without a list of programs, options or shell spellings. For example, `git pull`, `npm install`, `docker compose up` and `pytest tests/test_example.py` can all be reviewed when Codex requests a one-time command decision. A single request can contain a pipeline, several shell commands or a multiline script. Approval covers that entire request. Inspect all of it.

The chat belongs to a verified project. The command can run in a different absolute directory, including a subdirectory or a directory outside the project. When the two differ, the review shows both the project root and the command directory. A project rename alone keeps the same review valid. Changes to the project ID, root or chat placement invalidate it.

Unicode is supported. A project called `token-service` or a path containing `secret` is eligible. The complete review must fit the integration's Telegram text budget of 4,000 UTF-16 code units. The listener withholds a review if it would need truncation, contains misleading controls or embedded decision instructions, or matches credential patterns such as private keys, common token formats, password arguments and authenticated URLs. **An unlabeled or disguised secret may still reach Telegram.** Keep literal secrets out of commands and project metadata. Telegram retains messages in its own history. Link previews are disabled.

The listener checks the saved task, topic binding, group mapping, folder membership, account, private sole membership and original approval messages. It refreshes project metadata and checks the chat's current placement before replying. Review messages bypass the durable outbound queue. Only message identities are retained for context filtering. No queued approval survives a listener restart. These checks cannot make remote membership changes and a local stdio write atomic.

## Protocol and offline verification

Checked installed Codex CLI 0.177.4 with `codex app-server --stdio --help` and `codex app-server generate-json-schema --experimental --out <temporary-directory>` using an isolated home. The listener initializes with experimental API support. The relevant schemas are ServerRequest, CommandExecutionRequestApprovalParams/Response, TurnStartResponse and ServerRequestResolvedNotification.

* Only `item/commandExecution/requestApproval` of kind `command` can produce `accept` or `decline` on the original JSON-RPC ID and connection. The app-server reader stays active while the owner decides. Resolution, item completion, turn completion and interruption retire pending reviews. The listener never selects session decisions or amendments.
* Explicit environments, stdin, subcommand callbacks, network requests and additional permissions are unsupported. File-change prompts do not contain the exact patch. Permission-profile requests receive an empty grant. Other interactive methods get an error. Free-form reasons and parsed command hints never form part of the review.

Run from the worktree without live credentials. After `uv sync --offline --locked`, use the following offline checks.

```sh
PYTHONPATH=tests uv run --offline --locked python -m unittest test_approvals test_control_context test_codex test_control_group
uv run --offline --locked python -m unittest discover -s tests -v
```

On 2026-12-16, all 79 focused tests and all 459 tests in the full offline suite passed with Python 3.12.3 and Telethon 1.45.0. The verification used isolated home directories and temporary test fixtures.

Remaining live checks require a separate authorized window. Verify actual prompt fields and command quoting, private group owner metadata, Telegram delivery and source rereads, one benign rejection and one one-time approval, continued progress and independent final delivery. Confirm a long wait, request withdrawal, access loss, cancellation and reconnection with no reuse of prior IDs. Schema generation and scripted stdio do not exercise live permission decisions.

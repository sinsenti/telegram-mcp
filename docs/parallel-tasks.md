# Controlled parallelism for [#31](https://github.com/sinsenti/telegram-mcp/issues/31)

## Requirements and acceptance checks

1. Hold three independent project turns at barriers. A fourth stays pending until a slot opens. Repeat at a lower configured limit across two clients sharing state. A manual command competes for the same resources.
2. Keep admission order within a chat. Hold the head in Desktop or in another worker, queue another request for it and an unrelated project. Only the unrelated request can pass. Preserve the original input boundary on resumption.
3. Exercise identical, aliased and nested roots, common Git metadata, shared task folders and missing ownership. No conflicting writers may overlap. Unknown ownership fails closed.
4. Kill an owner before binding and after acceptance. Concurrent recovery must skip live owners, reclaim only abandoned claims, reconcile known results once and retain ambiguous external intents. A known conflict must leave unrelated capacity usable.
5. Interrupt or revoke one of two running tasks. Check exact chat and turn, independent previews, scoped queue visibility, report acknowledgements and retained files. Recheck account, group, folder epoch, topic and placement before side effects.
6. Exercise real temporary linked Git worktrees. Same-project concurrency requires a verified existing checkout, exact canonical Codex membership and explicit isolation of shared Git and external resources. Reject drift and ambiguous ownership. Never merge.
7. Require a fresh topic, confirmed project, base and branch, stable binding and restart protection against duplicate creation. Keep operational text out of context.

Use offline adapters, temporary state and deterministic barriers. Run focused tests after each slice and full unittest discovery before handoff.

The [owner's decision](https://github.com/sinsenti/telegram-mcp/issues/31#issuecomment-7774406705) settles item 7. Test only `#worktree new <name>` in a fresh project topic, with an Orca proposal and direct owner reply 1 or 2. Require exactly one verified checkout across duplicate confirmations, no agent at creation, no listing, selection, issue-number shortcut, fallback, rebinding or automatic deletion. Only a later #codex starts work.

## Running independent tasks

One listener starts up to three tasks by default. To change the limit, place `parallelism.json` beside `state.sqlite` in the state directory. Set `max_concurrent_tasks` to an integer from 1 to 32. A value of 1 provides serial execution. Restart all clients using this state after policy changes. Do not mix listener versions. The listener, CLI and MCP use the same file.

The listener scans pending requests in admission order. Each chat keeps that order across busy responses, cancellations and restarts. An independent project can use a free slot while a prior request waits, including during a transient failure to read that request. Account-wide pauses still apply. An idle dispatcher reports no recovery needed for a healthy turn owned by another worker. An observed Desktop writer holds the conflicting checkout while its request is pending. If an alias moves, both its original and current locations stay protected. Restore the alias or cancel the waiting request after checking the writer. Recovery also protects both paths for an interrupted external turn. The integration cannot detect all external writers or atomically exclude a Desktop start between an idle check and turn submission. Avoid other writers on these checkouts.

`#queue` and `#status` show requests within their original scopes. Queue position means admission order, not a prediction of which task starts next. Local `monitor_status.capacity` counts live claims, including manual work. A lost external turn can reserve additional capacity until reconciled. A targeted `reconcile_reports` can proceed beside unrelated work. Bulk reconciliation, routing changes and checkout creation still require exclusive state access.

Git checks run outside the event loop and SQLite writer transaction. The scheduler checks the saved rows again when claiming a slot. Clients coordinate progress edits through SQLite and one local lock file per receipt. These files remain in the state directory after completion.

## Using an existing worktree

A project group keeps its original catalog project ID and sole root. For existing linked Git worktrees, an operator can map a fresh topic locally by project ID and exact branch. No Telegram path or checkout selector is accepted. Example policy with fictitious group, topic and project IDs follows.

```json
{
  "max_concurrent_tasks": 3,
  "worktrees": {
    "-100123:42": {
      "project_id": "project-id",
      "branch": "voice-messages",
      "exclusive_resources": ["test-database"]
    },
    "-100123:47": {
      "project_id": "project-id",
      "branch": "transcripts",
      "exclusive_resources": []
    }
  }
}
```

Omit `exclusive_resources` to serialize with other users of the same Git repository. Including the list asserts that the topic is limited to checkout-local changes plus the listed exclusive resources. Use identical names for any shared service, port, deployment, database or external output directory. An empty list asserts no shared writes. Only declare this for trusted, isolated tasks. The scheduler cannot sandbox arbitrary tools or infer resource use from a prompt. Leave the field absent for operations affecting shared refs, remotes, hooks, configuration or other checkouts. Never run merges automatically.

Git must report a unique registered branch, actual checkout root, distinct administrative directory and the same common directory as the project. Detached, changed, missing and conflicting checkouts are rejected. Only exact canonical Codex membership can qualify a worktree chat. A new task can create a chat, or use the existing chat linking flow before starting locally configured work. The app-server must retain the exact project ID and checkout cwd at turn start. If it refuses off-root placement, stop and inspect the chat. There is no root fallback. Desktop sidebar placement has not been tested.

## Creating a named checkout from Telegram

1. Open a fresh, non-General topic in the assigned project group. Use a project with an attached local Git branch and a locally registered Orca repository.
2. Send `#worktree new voice-messages`. The branch name must start with an ASCII letter and contain only letters, digits, hyphens and underscores, up to 63 characters.
3. Review the project, proposed branch, current local base branch and exact commit, and Orca as manager. Uncommitted changes are excluded. Reply directly within five minutes with `1` to confirm or `2` to cancel. Reconnecting invalidates the prompt.
4. Wait for the binding confirmation, then send `#codex` with the task. Reuse this topic for follow-ups. A newly created checkout defaults to serialized access within its repository. To opt in to same-project concurrency, add its matching branch and resources to the local policy above.

The confirmation message ID is the lower bound for subsequent task requests. Older #codex messages are excluded from task context. Delayed requests from before confirmation cannot start work in the new checkout. A saved reservation missing this boundary requires manual inspection. While Orca runs, execution is exclusive and the listener can still admit messages and observe folder removal.

Creation uses the local Orca CLI from `ORCA_CLI_COMMAND` or `orca-ide` on PATH. It requests a checkout without an agent, with setup skipped, no parent and no activation. Orca may open its default terminal. The integration performs no fetch, merge, checkout deletion or automatic cleanup. No listing, selection, issue-number shortcut, or Git-only fallback is available. If Orca is missing, restore the CLI before proposing again. After submission, timeout, malformed output, unexpected branch, access loss or a crash can leave an unresolved reservation. Inspect Orca and Git locally before taking further action. The integration never repeats that create automatically, silently redirects the topic or removes uncertain files.

## Verification and integration boundaries

Tests use temporary SQLite state, temporary Git repositories, a substitute Orca executable and isolated app-server peers. No live Telegram account, Desktop, Orca checkout or listener deployment was used. Run `uv run --offline --locked python -m unittest discover -s tests` for the full suite.

When integrating #26, preserve the per-request and per-turn preview key and clear only the finishing run. When integrating #29, bind each approval to the exact connection, chat, turn and request. Closing a different execution scope must never answer or drop a pending approval. Recheck both changes against cancellation, recovery and folder removal.

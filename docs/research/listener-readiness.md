# Can the listener accept and finish a request?

Source review on 2026-12-15. No live account or running service was checked.

**A group can say “ready” while dispatch is blocked.** [Group activation](../../telegram_integration/monitoring.py#L99-L139) posts readiness and advances the message cutoff. Only afterwards does the [listener](../../telegram_integration/listener.py#L55-L66) run Telegram catch-up, application discovery and recovery. It prints those outcomes and starts the workers even if recovery returns `busy` or `blocked`. Treat readiness as a signal for fresh messages in that group.

## Startup and recovery

- The [manual CLI](../../telegram_integration/cli.py#L56-L90) reads the repository’s `.env` and uses `<root>/.local`. The [listener](../../telegram_integration/listener.py#L74-L105) needs exported credentials, an authorized session and a selected folder. It holds an exclusive lock per state directory. Use the [documented launch command](../../README.md#L57-L63) from the repository root so both entry points use the same session and database.
- [Recovery](../../telegram_integration/recovery.py#L76-L152) can start captured work, observe an existing turn or reconcile delivery. An unresolved chat creation or still-running turn retains its phase. This [blocks subsequent dispatch](../../telegram_integration/monitoring.py#L260-L263) and [manual execution](../../telegram_integration/application.py#L223-L240). A paused task alone does not imply a global stop. Check the [actual blocking conditions](../../telegram_integration/monitoring.py#L27-L36).
- The [listener loops](../../telegram_integration/listener.py#L42-L69) never repeat startup recovery. If a turn finishes after that check, dispatch can remain blocked until another recovery pass. A manual `recover` can execute work and send results, so keep it separate from health checks.

## Health gaps and suggested tests

[Monitor status](../../telegram_integration/monitoring.py#L89-L98) always labels the SQLite snapshot `monitoring`. It includes group and queue state but no heartbeat. The [command CLI](../../telegram_integration/cli.py#L73-L90) connects to Telegram before querying it. The [listener](../../telegram_integration/listener.py#L42-L72) waits for disconnection and only gathers worker tasks during cleanup. An uncaught worker failure can leave the process connected.

1. With temporary state and fake adapters, stop the listener after activation. Verify that a proposed offline health check distinguishes stale group readiness from a live process without opening Telegram.
2. Extend the [startup recovery test](../../tests/test_known_recovery.py#L343-L357) with a still-running turn that later completes and a pending request. Verify the blocker is visible, a second observation delivers the original result once, and the next request can start without replaying the first.
3. Fail dispatch and refresh independently while the fake client stays connected. Require an observable failure or supervised exit. Track active work separately from idle polling so a long Codex turn does not look like a dead worker.

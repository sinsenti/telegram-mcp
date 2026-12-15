# Does the listener need Codex Desktop open?

**The manually started listener has no direct dependency on a Desktop window or process.** The [listener](../../telegram_integration/listener.py#L74-L105) owns its Telegram connection, state lock and workers. Its [Codex adapter](../../telegram_integration/codex.py#L123-L179) starts child processes with `codex app-server --stdio`. Whether every dependency remains available after Desktop quits still needs a live check.

## What must remain available

- The listener checks Telegram authorization separately. Codex needs a [working CLI configuration](../../README.md#L53). [Codex authentication](https://developers.openai.com/codex/auth/) can reuse cached credentials and may require renewed sign-in. Window visibility tells us neither account's status.
- Each [catalog refresh](../../telegram_integration/catalog.py#L26-L61) launches a [short-lived server](../../telegram_integration/catalog.py#L74-L122) to page through experimental `project/list`. [Routing](../../telegram_integration/application.py#L303-L336) checks the saved project ID and working directory against fresh data. Even if Desktop has never run, the selected project must already be registered and accessible.
- A [new chat](../../telegram_integration/codex.py#L164-L179) keeps its server through the first turn. A saved ID alone cannot guarantee resumable history before that turn. [Follow-ups](../../telegram_integration/codex.py#L225-L243) resume the same chat in another process. The [active-work check](../../telegram_integration/codex.py#L291-L309) precedes turn start, leaving a race with simultaneous Desktop input.

## What closing something means

| Event | Expected behavior from the code |
| --- | --- |
| Close the window | The listener has no window event handler. Check separately whether Desktop actually exited. |
| Quit Desktop or leave it unopened | Neither action directly stops the listener or its child server. Expect work to continue if the dependencies above remain available. Verify sidebar placement separately on reopening, as in the [routing check](../project-routing.md#completed-live-acceptance). |
| Lose the active CLI server | [End of stream](../../telegram_integration/codex.py#L42-L74) blocks the connection. Completion and cancellation are both unproven. [Recovery](../../telegram_integration/recovery.py#L39-L56) looks up the original turn by known ID or exact request correlation. [Unresolved execution](../../telegram_integration/recovery.py#L112-L137) stays blocked without replay. |
| Close the listener terminal | If this ends the foreground listener, monitoring stops. [Orderly shutdown](../../telegram_integration/listener.py#L55-L95) cancels workers and closes resources. Abrupt termination may bypass cleanup. Restart with the same state directory for startup recovery. |

## Evidence and remaining checks

On 2026-12-15, installed Codex CLI 0.177.4 advertised stdio in `codex app-server --help`. `codex login status` reported a login and `CodexProjectCatalog().refresh()` returned projects. All 27 tests matching `tests/test_codex*.py` passed, including [server ownership](../../tests/test_codex.py#L63-L123) and [lost acknowledgments](../../tests/test_codex_intents.py). These checks did not run a live turn or change Desktop state.

For [#25](https://github.com/sinsenti/telegram-mcp/issues/25), compare never launched this session, window closed, quit idle and quit mid-turn. Observe listener and child survival separately. Reopen and verify one result and continuation in the same chat topic and task folder. Test child loss and listener exit independently with isolated work.

# Local listener health

Run `telegram-codex health` in the repository or `telegram-codex --root PATH health` elsewhere. This reads the listener lock, the last local snapshot and aggregate recovery counts in the state database. It works without Telegram credentials, even when the listener is stopped.

- `listener` indicates lock ownership. Only a running listener with a fresh snapshot can report connected workers. A stale snapshot means the clock moved backwards or no local observation arrived for 120 seconds.
- `connection` and `authorization` describe Telegram. `codex` distinguishes a missing CLI, an installed executable and an observed active turn. Installation alone cannot establish Codex sign-in or service availability.
- `dispatch` and `refresh` report each loop independently. The listener checks every minute. After 120 seconds without activity it flags a stalled loop. A live accepted Codex turn counts as activity only for the worker running it. The combined dispatch status reports `stalled` first, then `exited`, then `active_turn` so a healthy turn cannot hide a failed worker.
- `checked_at` and `last_sync` are Unix timestamps. The latter records the last successful catch-up batch across restarts. A null value means no time is known.
- `recovery_blockers` counts retained work by category. An empty object means no known blockers. Unknown means the database could not be read. Health never retries execution or delivery.

## Background recovery

The PID printed by `start` belongs to the supervisor. It holds the session lock while the listener runs and between attempts. After an unexpected exit, the supervisor launches one listener against the same saved state. Retries wait one second initially and double up to five minutes. Five minutes of continuous runtime resets the delay and `crash_count`.

During a retry delay, `listener` shows `stopped` and `supervisor` shows `backoff`, changing to `crash_loop` from the third consecutive failure. While a replacement runs, `supervisor` shows `running`. Check the connection and worker fields for readiness.

Use `stop` to cancel recovery or `restart` to begin a fresh session with the saved queue. Sending SIGTERM to the supervisor also ends the session. A machine shutdown requires a fresh manual start.

## Private alerts

After more than two minutes offline, the listener sends one summary to the designated Codex Control group. It counts requests admitted by the catch-up batch, previously unfinished requests completed during recovery and requests still pending before dispatch resumes. The summary marks incomplete or unknown observations. If privacy or folder access cannot be verified, the summary waits for a verified connection to the same group.

Persistent worker failures, crash loops and Codex sign-in problems also trigger a private message when Telegram is available. The background supervisor tries Ubuntu desktop notifications through `notify-send`, including instructions if Telegram sign-in expires. A working desktop notification service is optional. Neither a posted Telegram message nor an accepted desktop notification confirms that a device displayed an alert.

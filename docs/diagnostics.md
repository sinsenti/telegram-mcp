# Listener diagnostics

From the repository root, use `uv run --locked telegram-codex logs`. This reads local files only, including archived entries. The listener can be stopped. Use `--root /path/to/repository` before `logs` to select another repository.

```sh
telegram-codex logs --since 2h --level warning
telegram-codex logs --lines 20 --follow
telegram-codex logs --lines 0 -f --level debug
```

The default is the last 100 matching entries, oldest first. The level is an exact match, case insensitive. Durations accept seconds (`s`), minutes (`m`), hours (`h`) or days (`d`). Follow waits for new entries until Ctrl+C.

The listener records INFO and higher by default. Launch the listener with `--debug` to include routine events for that run. Each entry contains a UTC timestamp, severity and predefined operation and status names. Unknown statuses appear as `unknown`. No messages, identities, paths or exception details are included.

The listener keeps private logs under the state directory's `logs/` subdirectory. At startup and on writes it rotates across UTC days or before exceeding 10 MB, compresses archives with gzip, drops archives older than 14 days and prunes the oldest first to keep active and archived files within 100 MB total.

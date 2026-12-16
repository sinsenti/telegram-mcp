# Claim task resources across processes

For [#31](https://github.com/sinsenti/telegram-mcp/issues/31), the listener and manual clients share durable SQLite claims and OS-locked slots so independent tasks can run concurrently and recovery can identify abandoned work. Preserve each group's single catalog root and require verified checkout identity, exact Codex placement and explicit resource isolation for parallel work in one repository. Reserve each confirmed topic and branch before asking Orca to create a checkout so a crash cannot trigger duplicate creation.

## Consequences

An external writer can outlive a slot, so recovery protects the original and current locations until reconciliation. An ambiguous Orca outcome requires local inspection. See [parallel tasks](../parallel-tasks.md) for resource declarations and operational limits.

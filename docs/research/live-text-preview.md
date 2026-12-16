# Can project groups show live Codex text?

Source review for [#26](https://github.com/sinsenti/telegram-mcp/issues/26) on 2026-12-16. No live account or phone tests.

**Keep the user account and edit one progress reply with completed commentary.** Telegram [live drafts](https://core.telegram.org/api/bots/ai) allow both user and bot senders, but the recipient must be an individual user. The topic field covers bot forums. The Bot API's [sendMessageDraft](https://core.telegram.org/bots/api#sendmessagedraft) also requires a private chat. Switching to a bot would leave [project group topics](../adr/0002-organize-project-groups-in-a-folder.md) outside that feature.

Telegram allows users to [edit a message](https://core.telegram.org/method/messages.editMessage) by peer and message ID. The [adapter](../../telegram_integration/telegram.py#L363-L387) already sends a silent reply in the source topic and edits it in place. This is a persistent message. If access disappears before cleanup, its last preview may remain visible.

## Where to draw the line

The installed Codex CLI 0.177.4 schema can be reproduced with `codex app-server generate-ts --out <temporary-directory>`. Compare `v2/AgentMessageDeltaNotification.ts`, `v2/ItemStartedNotification.ts`, `v2/ThreadItem.ts` and `MessagePhase.ts`. A delta carries only thread ID, turn ID, item ID and text. Those three IDs can link it to a started item, but phase can be null and the delta carries no moderation metadata. A harmless prefix can also become a sensitive diagnostic once completed.

Discard deltas, unknown phases, partial answers, tool output and reasoning. The [turn requests structured output](../../telegram_integration/codex.py#L353-L361), so final fragments may be JSON. The [existing callback](../../telegram_integration/codex.py#L405-L434) selects completed commentary for the accepted chat and turn with no moderation payload. Only the text of that user-facing event is eligible. Its contents are not a basis for deciding whether an event is commentary.

## Original recommendations

- Coalesce updates to the latest eligible text. The [receipt loop](../../telegram_integration/progress.py#L155-L221) uses a fixed 60-second retry after errors and clears it on a stage change. Honor Telegram's [flood wait](https://core.telegram.org/api/errors#420-flood) across stage changes without blocking final replies or attachments. The published live-draft limits apply to typing actions.
- Extend [receipt tests](../../tests/test_progress.py#L45-L114) with long Unicode text, deletion, disconnection, revoked access and a delayed edit racing completion. Verify no replacement receipt, no preview in task context, and one independent final delivery. Check rendering and notification counts on a phone.

## Implementation recheck (#26)

Rechecked the linked Telegram live-draft and edit documentation and regenerated
the installed 0.177.4 schema offline. The group limitation and delta fields
are unchanged. Per the [owner clarification](https://github.com/sinsenti/telegram-mcp/issues/26),
[commentary previews](../monitoring.md#codex-commentary-previews-26) are on by
default. The boundary is `item/completed` → `agentMessage` → `commentary` for
the accepted thread and turn, not wording or a requested response style.
Only `text` is forwarded, never metadata. Code, paths, JSON examples and
private project details in genuine chat commentary are visible to topic
readers. Use `TELEGRAM_LIVE_PREVIEW=0` when that is inappropriate.

Telethon 1.45.0 `client/users.py` does not forward the per-call flood threshold
and consults the client property for new waits. A task-local override prevents
a short wait being hidden inside a three-second receipt timeout. Recheck this
behavior on dependency upgrades. Lost acknowledgments after submission remain
uncertain: no replacement receipt. Telegram does not guarantee cleanup of an
already submitted edit after a timeout or loss of access.

**Still requires a phone and separate authorization:** compare disabled/enabled
long tasks in the original topic. Check multilingual text, code indentation,
literal Markdown, emoji near the truncation boundary, changes across a
minute and reconnect, and cleanup when completion races an edit. Delete one
receipt; remove access in a separate run. Check for no replacement, no stale
edits after readmission, and no receipt in a follow-up. Count pushes, sounds and
vibrations with the phone locked and unlocked; distinguish the silent receipt
and its edits from each new final reply and file. Verify exactly one result set
after reconnect. Do not induce a live flood wait.

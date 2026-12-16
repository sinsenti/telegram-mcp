# Can project groups show live Codex text?

Source review for [#26](https://github.com/sinsenti/telegram-mcp/issues/26) on 2026-12-16. No live account or phone tests.

**Keep the user account and edit one progress reply with completed commentary.** Telegram [live drafts](https://core.telegram.org/api/bots/ai) allow both user and bot senders, but the recipient must be an individual user. The topic field covers bot forums. The Bot API's [sendMessageDraft](https://core.telegram.org/bots/api#sendmessagedraft) also requires a private chat. Switching to a bot would leave [project group topics](../adr/0002-organize-project-groups-in-a-folder.md) outside that feature.

Telegram allows users to [edit a message](https://core.telegram.org/method/messages.editMessage) by peer and message ID. The [adapter](../../telegram_integration/telegram.py#L363-L387) already sends a silent reply in the source topic and edits it in place. This is a persistent message. If access disappears before cleanup, its last preview may remain visible.

## Where to draw the line

The installed Codex CLI 0.177.4 schema can be reproduced with `codex app-server generate-ts --out <temporary-directory>`. Compare `v2/AgentMessageDeltaNotification.ts`, `v2/ItemStartedNotification.ts`, `v2/ThreadItem.ts` and `MessagePhase.ts`. A delta carries only thread ID, turn ID, item ID and text. Those three IDs can link it to a started item, but phase can be null and the delta carries no moderation metadata. A harmless prefix can also become a sensitive diagnostic once completed.

Discard deltas, unknown phases, partial answers, tool output and reasoning. The [turn requests structured output](../../telegram_integration/codex.py#L353-L361), so final fragments may be JSON. The [existing callback](../../telegram_integration/codex.py#L405-L434) selects completed commentary for the accepted chat and turn with no moderation payload. The [prose filter](../../telegram_integration/progress.py#L12-L26) rejects some sensitive patterns but cannot establish confidentiality. Keep previews optional and fall back to stage alone whenever uncertain.

## Before enabling more frequent updates

- Coalesce updates to the latest eligible text. The [receipt loop](../../telegram_integration/progress.py#L155-L221) uses a fixed 60-second retry after errors and clears it on a stage change. Honor Telegram's [flood wait](https://core.telegram.org/api/errors#420-flood) across stage changes without blocking final replies or attachments. The published live-draft limits apply to typing actions.
- Extend [receipt tests](../../tests/test_progress.py#L45-L114) with long Unicode text, deletion, disconnection, revoked access and a delayed edit racing completion. Verify no replacement receipt, no preview in task context, and one independent final delivery. Check rendering and notification counts on a phone.

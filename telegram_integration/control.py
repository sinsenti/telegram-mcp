"""A single, explicitly designated destination for cross-project messages."""
import json

from .contracts import Blocked


class ControlGroup:
    def __init__(self, app):
        self.app = app

    def _setting(self):
        row = self.app.db.execute("SELECT value FROM settings WHERE key='control_group'").fetchone()
        return json.loads(row[0]) if row else {}

    def is_group(self, group):
        return self._setting().get('group_id') == group

    def status(self):
        setting = self._setting()
        setting.pop('account_id', None)
        return setting or {'status': 'unconfigured'}

    def _save(self, setting):
        with self.app.db:
            self.app.db.execute("INSERT OR REPLACE INTO settings VALUES ('control_group', ?)",
                                (json.dumps(setting),))

    async def configure(self, group):
        app = self.app
        if type(group) is not int or group == 0:
            raise Blocked('Select a stable Telegram group ID')
        if app.db.execute("""
                SELECT 1 FROM group_projects WHERE id=?
                UNION ALL SELECT 1 FROM tasks WHERE json_extract(data, '$.group_id')=?
                UNION ALL SELECT 1 FROM trigger_requests WHERE group_id=? AND status IN ('pending','running','uncertain')
                LIMIT 1
        """, (group, group, group)).fetchone():
            raise Blocked('Select a dedicated group without project tasks or assignments')
        await app._access(group)
        owner = await app.telegram.self_id()
        account = app.db.execute("SELECT value FROM settings WHERE key='monitor_account'").fetchone()
        if account and int(account[0]) != owner:
            raise Blocked('Use the original monitoring account')
        try:
            verified = await app.telegram.owner_only(group, owner)
        except Exception:
            verified = False
        if verified is not True:
            raise Blocked('Codex Control requires a private owner-only group')
        self._save(dict(group_id=group, account_id=owner, status='verified'))
        return {'status': 'configured', 'group_id': group}

    def require_project_group(self, group):
        if self.is_group(group):
            raise Blocked('Codex Control is reserved for operations')

    def mark_unverified(self):
        self.app.reviews.invalidate()
        setting = self._setting()
        reason = 'Check Codex folder access and private owner-only membership for Codex Control'
        if setting and setting['status'] != 'blocked':
            self._save(dict(setting, status='blocked', reason=reason))
        return reason

    async def require_access(self, group):
        setting = self._setting()
        if not setting or setting['group_id'] != group:
            raise Blocked('Select the designated Codex Control group')
        try:
            await self.app._access(group)
            owner = await self.app.telegram.self_id()
            verified = (owner == setting['account_id']
                        and await self.app.telegram.owner_only(group, owner) is True)
        except Exception:
            verified = False
        if not self.is_group(group):
            raise Blocked('The designated Codex Control group changed')
        if not verified:
            raise Blocked(self.mark_unverified())
        if setting['status'] != 'verified':
            self._save(dict(group_id=group, account_id=owner, status='verified'))

        return owner

    async def send(self, text, *, operation_key, message_id=None, topic_id=None):
        group = self._setting().get('group_id')
        await self.require_access(group)
        return await self.app._send_generated('text', group, message_id, text, topic_id,
                                              operation_key=f'control:{group}:{operation_key}')

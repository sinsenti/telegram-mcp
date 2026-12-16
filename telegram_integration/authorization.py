"""Stable owner checks for queued work. Keep account identifiers out of reports."""
import hashlib


def setting(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


async def check_codex(app):
    if not hasattr(app.codex, 'account_identity'):
        return
    identity = await app.codex.account_identity()
    if identity is None:
        return dict(status='pending', service='codex',
                    reason='Run codex login with the original account to resume queued work.')
    digest = hashlib.sha256(identity.encode()).hexdigest()
    with app.db:
        app.db.execute("INSERT OR IGNORE INTO settings VALUES ('codex_owner', ?)", (digest,))
    if setting(app.db, 'codex_owner') != digest:
        return dict(status='pending', service='codex',
                    reason='Codex account changed. Run codex login with the original account.')

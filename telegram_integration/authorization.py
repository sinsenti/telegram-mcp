"""Stable owner checks for queued work. Keep account identifiers out of reports."""
import hashlib

from telethon import errors

from .contracts import Blocked
from .reconnection import TELEGRAM_HELP, TelegramAuthorizationRequired


TELEGRAM_ERRORS = (errors.UnauthorizedError, errors.AuthKeyDuplicatedError, TelegramAuthorizationRequired)
CODEX_HELP = 'Run codex login with the original account to resume queued work.'
API_KEY_MODE = 'apiKey'
UNVERIFIED_HELP = ('Codex cannot verify the original API-key account after sign-out. '
                   'Keep work paused and review the original requests before resubmitting.')
GUIDANCE = {'telegram': TELEGRAM_HELP, 'codex': CODEX_HELP}


class CodexAuthorizationRequired(Blocked):
    def __init__(self):
        super().__init__(CODEX_HELP)


def setting(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def sign_in_required(db):
    return {service: UNVERIFIED_HELP if status == 'unverified' else text
            for service, text in GUIDANCE.items()
            if (status := setting(db, service + '_sign_in'))}


def require_sign_in(db, service):
    with db:
        db.execute("INSERT OR IGNORE INTO settings VALUES (?, 'required')", (service + '_sign_in',))
    return dict(status='pending', service=service, reason=GUIDANCE[service], sign_in=True)


def renewed(db, service):
    key = service + '_sign_in'
    if setting(db, key):
        with db:
            db.execute("DELETE FROM settings WHERE key=?", (key,))


async def check_codex(app):
    if not hasattr(app.codex, 'account_identity'):
        return
    try:
        identity = await app.codex.account_identity()
    except CodexAuthorizationRequired:
        return require_sign_in(app.db, 'codex')
    except (FileNotFoundError, PermissionError):
        return dict(status='pending', service='codex', reason='Codex executable unavailable.')
    except Exception:
        return dict(status='pending', service='codex', reason='Codex account check unavailable. Retrying.')
    if identity is None:
        return require_sign_in(app.db, 'codex')
    digest = hashlib.sha256(identity.encode()).hexdigest()
    if identity == API_KEY_MODE and setting(app.db, 'codex_sign_in'):
        with app.db:
            app.db.execute("UPDATE settings SET value='unverified' WHERE key='codex_sign_in'")
        return dict(status='pending', service='codex', reason=UNVERIFIED_HELP, sign_in=True)
    with app.db:
        app.db.execute("INSERT OR IGNORE INTO settings VALUES ('codex_owner', ?)", (digest,))
    if setting(app.db, 'codex_owner') != digest:
        return require_sign_in(app.db, 'codex')
    renewed(app.db, 'codex')


async def check_telegram(app):
    owner = setting(app.db, 'monitor_account')
    if owner and await app.telegram.self_id() != int(owner):
        raise TelegramAuthorizationRequired(TELEGRAM_HELP)
    renewed(app.db, 'telegram')

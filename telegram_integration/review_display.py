"""Validate what can be shown verbatim in a private command review."""
import base64
import binascii
import re
import unicodedata

from .contracts import fits_telegram

TOKEN_BYTES = 8
TOKEN_PATTERN = rf'[a-f0-9]{{{2 * TOKEN_BYTES}}}'

# Match credential formats and explicit values, not ordinary project vocabulary.
_CREDENTIAL = re.compile(
    r"(?i)(?:\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|(?<!\w)(?:sk[-_]|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{12,}"
    r"|[?&](?:x-amz-signature|signature|sig|access_key|key)=\S|\bbot\d+:\S+|\b\d+:[A-Za-z0-9_-]{35}"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\bAIza[\w-]{35}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bbearer\s+[\w+/=-]+"
    r"|(?:aws_(?:secret_access_key|access_key_id)|token|secret|passw(?:or)?d|credential|api[-_]?key|authorization|cookie)[\"']?\s*[:=]\s*\S"
    r"|(?:^|\s)(?:--(?:[\w-]*[-_])?(?:token|password|passwd|secret|api[-_]?key|cookie|credentials?))(?:\s+|=)\S"
    r"|(?:^|\s)(?:-[uU]\s*|--(?:proxy-)?user(?:\s+|=))[^\s:]+:\S"
    r"|\w+://[^/\s@]+@)"
)


# Short options are tool-specific. For example, -p is also a port or path.
_SENSITIVE_OPTION = re.compile(
    r"\b(?:docker\s+login|sshpass)\b[^;&|\n]*\s-p\s*\S"
    r"|\bcurl\b[^;&|\n]*\s-b\s*[^\s=]+=\S"
)


def _basic_credentials(text):
    # Basic auth encodes a username and password separated by a colon.
    for encoded in re.findall(r'(?i)\bbasic\s+([a-z0-9+/]+={0,2})', text):
        try:
            if b':' in base64.b64decode(encoded + '=='):
                return True
        except binascii.Error:
            continue
    return False


_DECISION = re.compile(rf'#(?:approve|reject)\s+{TOKEN_PATTERN}\b', re.IGNORECASE)


def displayable(value, *, command=False):
    if not isinstance(value, str) or not value.strip():
        return False
    for char in value:
        if command and char in '\n\t':
            continue
        # Keep joiners used in natural writing and emoji. Other format controls
        # can silently hide text or change the visual order of a path.
        if char not in '\u200c\u200d' and unicodedata.category(char) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp'):
            return False
    if not fits_telegram(value):
        return False

    # Inspect a normalized copy only. Telegram receives the original verbatim.
    text = ''.join(c for c in unicodedata.normalize('NFKC', value)
                   if unicodedata.category(c) not in ('Cf', 'Mn'))
    return (not _DECISION.search(text)
            and not _CREDENTIAL.search(text)
            and not _basic_credentials(text)
            and not (command and _SENSITIVE_OPTION.search(text)))

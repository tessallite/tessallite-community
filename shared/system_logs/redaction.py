"""Remove credentials before raw messages cross the log storage boundary."""

from __future__ import annotations

import os
import re

from shared.auth.pat import PAT_SCHEME_PREFIX

# A cookie header can contain any number of semicolon-separated values.
_COOKIE = re.compile(r"(\b(?:set-)?cookie[\t ]*[:=][\t ]*)[^\r\n]+", re.IGNORECASE)
_CREDENTIAL = re.compile(
    rf"(?<![\w-])(?:{re.escape(PAT_SCHEME_PREFIX)}[\w-]+|"
    r"eyJ[\w-]+\.[\w-]+\.[\w-]+)(?![\w-])"
)
_BARE_TOKEN = re.compile(
    r"(?<![\w-])"
    # Preserve ordinary request UUIDs while suppressing opaque token strings.
    r"(?![\da-fA-F]{8}-(?:[\da-fA-F]{4}-){3}[\da-fA-F]{12}\b)"
    r"[A-Za-z0-9_+/\-]{32,}={0,2}(?![\w-])"
)
_IDENTIFIER = re.compile(r"_?[a-z]{2,16}(?:_[a-z]{2,16}){2,}")
_TRACEBACK_PATH = re.compile(
    r'(?<=File ")(?:/[a-z][a-z_-]{0,30})+(?=\.py", line [0-9]+\b)'
)
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+", re.IGNORECASE)
_BEARER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9+/_.=-]+", re.IGNORECASE)
_PEM_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?"
    r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----",
    re.IGNORECASE | re.DOTALL,
)
_SECRET_KEY = (
    r"(?:(?:[A-Za-z][A-Za-z0-9]*[_./-])*"
    r"(?:password|passwd|passphrase|secret|token|api[_-]?key|"
    r"authorization|cookie|credential[_-]?encryption[_-]?key|"
    r"credentials?|private[_-]?key|private[_-]?token|"
    r"session[_-]?token|client[_-]?secret|access[_-]?key|"
    r"cloud[_-]?(?:credential|secret|token|key)|"
    r"service[_-]?account[_-]?key)"
    r"(?:[_./-][A-Za-z0-9]+)*)"
)
_SECRET = re.compile(
    r"([\"']?" + _SECRET_KEY + r"[\"']?\s*[:=]\s*)"
    r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}&]+)",
    re.IGNORECASE,
)


def _redact_opaque(match: re.Match[str]) -> str:
    # Only preserve word-like identifiers and Python source locations.
    # Explicit credentials have already been removed, even inside paths.
    value = match.group()
    if _IDENTIFIER.fullmatch(value) or _TRACEBACK_PATH.match(match.string, match.start()):
        return value
    return "[REDACTED]"


def redact(message: str) -> str:
    """Redact URLs, auth fields, and configured secret values, including traces."""
    for key, value in os.environ.items():
        if len(value) >= 6 and re.search(
            r"PASSWORD|SECRET|TOKEN|KEY|DATABASE_URL", key
        ):
            message = message.replace(value, "[REDACTED]")
    message = _PEM_PRIVATE_KEY.sub("[REDACTED_PRIVATE_KEY]", message)
    message = _URL.sub("[REDACTED_URL]", message)
    message = _BEARER.sub("[REDACTED_AUTH]", message)
    message = _COOKIE.sub(r"\1[REDACTED]", message)
    message = _SECRET.sub(r"\1[REDACTED]", message)
    message = _CREDENTIAL.sub("[REDACTED]", message)
    return _BARE_TOKEN.sub(_redact_opaque, message)

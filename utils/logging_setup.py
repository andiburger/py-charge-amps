"""Central logging configuration with secret redaction.

Logs go to stdout (so `docker logs` works). The level is controlled with the
`LOG_LEVEL` environment variable (default: INFO).
"""

import logging
import os
import re
import sys

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
APP_LOGGER_NAME = "chargeamps"
_HANDLER_MARK = "_chargeamps_handler"

# key=value / key: value / "key": "value" pairs whose values must never be logged
_SECRET_KEYS = (
    "current_password",
    "new_password",
    "flask_secret_key",
    "client_secret",
    "clientsecret",
    "code_verifier",
    "access_token",
    "id_token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "token",
    "refreshtoken",
    "authorization",
    "email",
    "secret",
)
_KEYS_RE = "|".join(sorted(_SECRET_KEYS, key=len, reverse=True))
_KV_RE = re.compile(
    r"""(?ix)
    (["']?(?:%s)["']?\s*[:=]\s*)      # key and separator
    (?:Bearer\s+)?                     # optional Bearer prefix
    ("[^"]*"|'[^']*'|[^\s,;&}]+)       # value
    """
    % _KEYS_RE
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
REDACTED = "***"


def redact(text: str) -> str:
    """Mask credentials, tokens and e-mail addresses in free text."""
    if not text:
        return text
    text = _KV_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _BEARER_RE.sub(f"Bearer {REDACTED}", text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _EMAIL_RE.sub(REDACTED, text)
    return text


class RedactingFilter(logging.Filter):
    """Redacts secrets from the fully formatted message and exception text."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # malformed format string / args must not break logging
            message = str(record.msg)
        record.msg = redact(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


def resolve_level(raw: str | None = None) -> int:
    """Translate LOG_LEVEL (name or number) into a logging level, defaulting to INFO."""
    value = (raw if raw is not None else os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    if value.isdigit():
        return int(value)
    level = logging.getLevelName(value)
    return level if isinstance(level, int) else logging.INFO


def setup_logging(level: str | None = None, stream=None) -> logging.Logger:
    """Configure the application logger (idempotent) and return it."""
    logger = logging.getLogger(APP_LOGGER_NAME)
    logger.setLevel(resolve_level(level))
    logger.propagate = False

    handler = next(
        (h for h in logger.handlers if getattr(h, _HANDLER_MARK, False)), None
    )
    if handler is None:
        handler = logging.StreamHandler(stream or sys.stdout)
        setattr(handler, _HANDLER_MARK, True)
        handler.addFilter(RedactingFilter())
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        logger.addHandler(handler)
    elif stream is not None:
        handler.setStream(stream)
    handler.setLevel(logging.NOTSET)
    return logger


def get_logger(name: str) -> logging.Logger:
    """Return a child of the application logger."""
    return logging.getLogger(f"{APP_LOGGER_NAME}.{name}")

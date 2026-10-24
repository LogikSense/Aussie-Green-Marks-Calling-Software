"""Structured logging with PII redaction.

Application logs are shipped to a third-party aggregator and retained far
longer than the records they describe. Previously the request logger emitted
contact names, phone numbers and whole provider payloads at INFO, which put
call content and personal data into that pipeline.

Two mechanisms, because either alone is insufficient:

* An explicit redaction helper for values a call site knows are sensitive.
* A filter that scrubs anything matching a phone number, email address or
  bearer-style token from every record, catching the call sites that forget.

Phone numbers are logged as a masked form (``+614····984``) rather than dropped
entirely, so an engineer can still correlate a log line with a specific call
without the log holding a dialable number.
"""
from __future__ import annotations

import logging
import re
import sys
from typing import Any, Optional

from app.core.config import settings

_EMAIL = re.compile(r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_E164 = re.compile(r"(?<![\w])\+(\d{1,3})(\d{4,11})(\d{3})(?![\w])")
_LONG_DIGITS = re.compile(r"(?<![\w+])(\d{9,15})(?![\w])")
_BEARER = re.compile(r"(?i)\b(bearer\s+|sk-|key_|pt[a-z0-9]{6,}|api[_-]?key[\"'=:\s]+)([A-Za-z0-9._\-]{8,})")

#: Field names whose values are replaced wholesale wherever they appear.
SENSITIVE_KEYS = frozenset(
    {
        "password",
        "new_password",
        "current_password",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "vapi_api_key",
        "vapiapikey",
        "crm_api_key",
        "crmapikey",
        "chatwoot_access_token",
        "auth_token",
        "authorization",
        "secret",
        "key_hash",
        "password_hash",
        "transcript",
        "summary",
        "recording_url",
        "recordingurl",
        "security_answer",
        "last_four_ssn",
        "date_of_birth",
    }
)

REDACTED = "[redacted]"


def mask_phone(number: Optional[str]) -> str:
    """``+61406511984`` -> ``+614····984``. Correlatable, not dialable."""
    value = (number or "").strip()
    if len(value) < 7:
        return REDACTED
    keep_front = 4 if value.startswith("+") else 3
    return f"{value[:keep_front]}····{value[-3:]}"


def mask_email(address: Optional[str]) -> str:
    value = (address or "").strip()
    if "@" not in value:
        return REDACTED
    name, _, domain = value.partition("@")
    return f"{name[:2]}***@{domain}"


def redact(value: Any) -> Any:
    """Recursively strip sensitive values from a structure before logging it."""
    if isinstance(value, dict):
        return {
            key: (REDACTED if str(key).lower() in SENSITIVE_KEYS else redact(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


def scrub_text(text: str) -> str:
    """Remove personal data and credentials from free text."""
    if not text:
        return text
    text = _BEARER.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _EMAIL.sub(lambda m: f"{m.group(1)}***{m.group(2)}", text)
    text = _E164.sub(lambda m: f"+{m.group(1)}····{m.group(3)}", text)
    text = _LONG_DIGITS.sub(lambda m: f"{m.group(1)[:3]}····{m.group(1)[-3:]}", text)
    return text


class RedactionFilter(logging.Filter):
    """Last line of defence for call sites that log a raw value."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = scrub_text(record.msg)
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {k: redact(v) for k, v in record.args.items()}
                else:
                    record.args = tuple(redact(arg) for arg in record.args)
        except Exception:  # pragma: no cover - logging must never raise
            return True
        return True


class _KeyValueFormatter(logging.Formatter):
    """Single-line key=value output: greppable locally, parseable by shippers."""

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        return base


def configure_logging() -> None:
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        _KeyValueFormatter(
            fmt="%(asctime)s level=%(levelname)s logger=%(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )
    handler.addFilter(RedactionFilter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # Access logs duplicate our own request middleware and carry query strings,
    # which is where tokens end up when a client puts one in a URL.
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)
    # Echoed SQL contains row values; never enable it implicitly.
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

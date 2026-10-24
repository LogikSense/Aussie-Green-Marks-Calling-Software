"""Shared column types.

JSONB is used on PostgreSQL so payloads stay indexable and queryable; the SQLite
variant keeps the test suite able to run without a server.
Money is Numeric, never float: binary floating point cannot represent decimal
currency exactly, and repeated debits accumulate error.
"""
from __future__ import annotations

from datetime import timezone

from sqlalchemy import JSON, DateTime, Numeric, TypeDecorator
from sqlalchemy.dialects.postgresql import JSONB

#: Structured payloads (provider snapshots, audit detail, capabilities).
JSONType = JSONB().with_variant(JSON(), "sqlite")

#: Currency amounts. 4 decimal places so per-second call pricing is exact.
Money = Numeric(precision=14, scale=4)


class UTCDateTime(TypeDecorator):
    """A timestamp that is always timezone-aware in Python.

    PostgreSQL's ``timestamptz`` returns aware datetimes, but SQLite has no
    timezone type and hands back naive ones, so the same comparison
    (``token.expires_at <= now``) works against one backend and raises
    ``TypeError`` against the other. Coercing on the way out makes the two
    behave identically, rather than scattering ``if tzinfo is None`` checks
    across every place a stored timestamp is compared.

    Naive values going *in* are treated as UTC, which is the only defensible
    reading: nothing in this system stores a local wall-clock time.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

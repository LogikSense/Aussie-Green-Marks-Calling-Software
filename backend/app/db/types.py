"""Shared column types.

JSONB is used on PostgreSQL so payloads stay indexable and queryable; the SQLite
variant keeps the test suite able to run without a server.
Money is Numeric, never float: binary floating point cannot represent decimal
currency exactly, and repeated debits accumulate error.
"""
from __future__ import annotations

from sqlalchemy import JSON, Numeric
from sqlalchemy.dialects.postgresql import JSONB

#: Structured payloads (provider snapshots, audit detail, capabilities).
JSONType = JSONB().with_variant(JSON(), "sqlite")

#: Currency amounts. 4 decimal places so per-second call pricing is exact.
Money = Numeric(precision=14, scale=4)

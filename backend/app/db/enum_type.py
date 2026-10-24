"""Enum column factory.

SQLAlchemy's ``Enum`` persists the *member name* by default (``"ACTIVE"``),
while every default, query filter and API payload in this codebase speaks the
member *value* (``"active"``). ``values_callable`` makes the stored form the
value, so the CHECK constraint, the server default and application code all
agree. Every enum column in the schema goes through this helper so the two can
never drift apart again.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Optional, Type

from sqlalchemy import Enum as SAEnum


def enum_column(
    python_enum: Type[Enum],
    *,
    length: int = 32,
    name: Optional[str] = None,
) -> SAEnum:
    return SAEnum(
        python_enum,
        native_enum=False,
        length=length,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
        name=name or python_enum.__name__.lower(),
    )


def enum_default(member: Enum) -> dict[str, Any]:
    """Matching Python-side and server-side defaults for an enum column."""
    return {"default": member, "server_default": member.value}

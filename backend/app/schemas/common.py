"""Shared response shapes.

Every list endpoint is paginated with a hard ceiling. The previous API returned
whole tables — `db.query(CampaignLead).all()` — and the frontend had no
pagination controls, so both sides assumed the dataset stayed small.
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Generic, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field

ItemT = TypeVar("ItemT")

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


class Schema(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PageParams(BaseModel):
    """Offset pagination, bounded so one request cannot ask for everything."""

    limit: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE
    offset: Annotated[int, Field(ge=0, le=1_000_000)] = 0


class Page(Schema, Generic[ItemT]):
    items: list[ItemT]
    total: int
    limit: int
    offset: int

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.items) < self.total

    @classmethod
    def of(cls, items: list[ItemT], *, total: int, params: PageParams) -> "Page[ItemT]":
        return cls(items=items, total=total, limit=params.limit, offset=params.offset)


class Acknowledged(Schema):
    """For actions whose only meaningful result is that they happened."""

    ok: bool = True
    message: Optional[str] = None

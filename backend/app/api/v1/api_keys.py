"""Programmatic API keys.

Keys live in the database. The previous implementation appended generated keys
to an in-process Python list, so they vanished on restart, never existed on a
second worker, and authenticated as whichever user happened to be first in the
users table.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, status
from sqlalchemy import select

from app.core.deps import AdminScope, Scope
from app.core.security import generate_opaque_token, hash_opaque_token
from app.models.auth import ApiKey
from app.schemas.common import Acknowledged
from app.schemas.models import ApiKeyCreatedOut, ApiKeyCreateRequest, ApiKeyOut

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api-keys", tags=["api-keys"])

KEY_PREFIX = "ock_"  # outcalling key


@router.get("", response_model=list[ApiKeyOut])
def list_api_keys(scope: Scope) -> list[ApiKeyOut]:
    """List this organisation's keys. Only prefixes; the keys are not stored."""
    rows = (
        scope.db.execute(scope.query(ApiKey).order_by(ApiKey.id.desc())).scalars().all()
    )
    return [ApiKeyOut.model_validate(row) for row in rows]


@router.post("", response_model=ApiKeyCreatedOut, status_code=status.HTTP_201_CREATED)
def create_api_key(data: ApiKeyCreateRequest, scope: AdminScope) -> ApiKeyCreatedOut:
    """Mint a key.

    A key acts as the user who created it, within their organisation — it never
    grants more than that person has.
    """
    raw_key = f"{KEY_PREFIX}{generate_opaque_token(32)}"

    record = ApiKey(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        name=data.name.strip()[:255],
        key_hash=hash_opaque_token(raw_key),
        key_prefix=raw_key[: len(KEY_PREFIX) + 6],
        expires_at=(
            datetime.now(timezone.utc) + timedelta(days=data.expires_in_days)
            if data.expires_in_days
            else None
        ),
        is_active=True,
    )
    scope.db.add(record)
    scope.commit()

    logger.info(
        "api_key_created tenant_id=%s user_id=%s prefix=%s",
        scope.tenant_id,
        scope.user_id,
        record.key_prefix,
    )
    return ApiKeyCreatedOut(key=raw_key, api_key=ApiKeyOut.model_validate(record))


@router.delete("/{key_id}", response_model=Acknowledged)
def revoke_api_key(key_id: int, scope: AdminScope) -> Acknowledged:
    record = scope.get(ApiKey, key_id, label="API key")
    record.is_active = False
    record.revoked_at = datetime.now(timezone.utc)
    scope.commit()
    return Acknowledged(message=f"Key {record.key_prefix}… revoked.")

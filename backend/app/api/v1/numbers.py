"""Phone-number inventory and caller-ID reputation.

Purchasing, assigning, releasing and rotating all spend money or change who can
be reached, so every mutating route requires at least supervisor, and releases
and rotations require admin. Previously any authenticated user could reassign
any number to any user and trigger a rotation that bought a replacement.
"""
from __future__ import annotations

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select

from app.core.deps import AdminScope, Scope, SupervisorScope
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.ratelimit import NUMBER_PURCHASE_PER_TENANT, limiter
from app.models.enums import NumberStatus, Provider
from app.models.telephony import PhoneNumber
from app.models.tenancy import User
from app.providers.registry import configured_number_providers
from app.schemas.common import Acknowledged, Page, PageParams
from app.schemas.models import (
    AssignNumberRequest,
    AvailableNumberOut,
    ComplaintRequest,
    NumberHealthOut,
    NumberOut,
    PurchaseNumberRequest,
    RotationResultOut,
)
from app.services import numbers as number_service, reputation

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/numbers", tags=["numbers"])


def _health(scope: Scope, number: PhoneNumber) -> NumberHealthOut:
    """Health is recomputed from evidence, not read from the cache columns."""
    result = reputation.evaluate(scope.db, number, persist=False)
    return NumberHealthOut(
        score=result.score,
        status=result.status,
        answer_rate=result.inputs.adjusted_answer_rate,
        scored_attempts=result.inputs.attempts,
        spam_complaints=result.inputs.spam_complaints,
        carrier_blocks=result.inputs.carrier_blocks,
        attestation=result.inputs.attestation,
        attestation_checked_at=number.attestation_checked_at,
        reasons=list(result.reasons),
    )


def _to_out(scope: Scope, number: PhoneNumber, *, with_health: bool = True) -> NumberOut:
    out = NumberOut.model_validate(number)
    if with_health:
        out.health = _health(scope, number)
    return out


@router.get("/providers", response_model=list[Provider])
def list_providers() -> list[Provider]:
    """Which number providers this deployment can actually use.

    The UI renders a tab per provider from this, so an operator is never shown
    a tab that can only return a configuration error.
    """
    return configured_number_providers(scope.db, scope.tenant_id)


@router.get("", response_model=Page[NumberOut])
def list_numbers(
    scope: Scope,
    params: Annotated[PageParams, Depends()],
    status_filter: Optional[NumberStatus] = Query(None, alias="status"),
    assigned_to_me: bool = False,
) -> Page[NumberOut]:
    query = scope.query(PhoneNumber)
    if status_filter is not None:
        query = query.where(PhoneNumber.status == status_filter)
    if assigned_to_me:
        query = query.where(PhoneNumber.assigned_to_user_id == scope.user_id)

    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = (
        scope.db.execute(
            query.order_by(PhoneNumber.id).offset(params.offset).limit(params.limit)
        )
        .scalars()
        .all()
    )
    return Page.of([_to_out(scope, row) for row in rows], total=total, params=params)


@router.get("/available", response_model=list[AvailableNumberOut])
async def search_available(
    scope: SupervisorScope,
    provider: Provider,
    country: Annotated[str, Query(min_length=2, max_length=2)] = "US",
    area_code: Optional[str] = Query(None, max_length=8),
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[AvailableNumberOut]:
    found = await number_service.search(
        provider=provider, country=country.upper(), area_code=area_code, limit=limit
    )
    return [AvailableNumberOut.model_validate(item.__dict__) for item in found]


@router.post("", response_model=NumberOut, status_code=status.HTTP_201_CREATED)
async def purchase_number(
    data: PurchaseNumberRequest, scope: SupervisorScope
) -> NumberOut:
    """Buy a number. Spends money, so it is rate limited per tenant."""
    limiter.check("number_purchase", str(scope.tenant_id), NUMBER_PURCHASE_PER_TENANT)

    assigned_to = data.assign_to_user_id
    if assigned_to is not None:
        scope.get(User, assigned_to, label="User")

    number = await number_service.purchase(
        scope.db,
        tenant_id=scope.tenant_id,
        provider=data.provider,
        phone_number=data.phone_number,
        assigned_to_user_id=assigned_to,
        actor_user_id=scope.user_id,
    )
    scope.commit()
    return _to_out(scope, number)


@router.post("/sync", response_model=Acknowledged)
async def sync_inventory(scope: SupervisorScope, provider: Provider) -> Acknowledged:
    """Reconcile with the carrier.

    Numbers the carrier no longer lists are marked released, so the dialer
    stops selecting a caller ID that does not exist.
    """
    changed = await number_service.sync_inventory(
        scope.db, tenant_id=scope.tenant_id, provider=provider
    )
    scope.commit()
    return Acknowledged(
        message=f"{changed} number{'s' if changed != 1 else ''} updated from {provider.value}."
        if changed
        else "Inventory already matches the carrier."
    )


@router.post("/{number_id}/assign", response_model=NumberOut)
def assign_number(
    number_id: int, data: AssignNumberRequest, scope: SupervisorScope
) -> NumberOut:
    """Assign a number to an agent, or unassign it.

    Both the number and the target user must belong to the caller's
    organisation — the previous endpoint checked neither.
    """
    number = scope.get(PhoneNumber, number_id, label="Number")
    if number.status is not NumberStatus.ACTIVE:
        raise ConflictError("That number is not active.")

    if data.user_id is not None:
        target = scope.get(User, data.user_id, label="User")
        number.assigned_to_user_id = target.id
        number.assignment_type = (data.assignment_type or "primary")[:32]
        number.is_spare = False
    else:
        number.assigned_to_user_id = None
        number.assignment_type = None

    scope.commit()
    return _to_out(scope, number)


@router.post("/{number_id}/spare", response_model=NumberOut)
def toggle_spare(number_id: int, scope: SupervisorScope, is_spare: bool = True) -> NumberOut:
    """Hold a number in reserve for rotation, or return it to service."""
    number = scope.get(PhoneNumber, number_id, label="Number")
    number.is_spare = is_spare
    if is_spare:
        number.assigned_to_user_id = None
        number.assignment_type = None
    scope.commit()
    return _to_out(scope, number)


@router.post("/{number_id}/complaint", response_model=NumberOut)
def report_complaint(
    number_id: int, data: ComplaintRequest, scope: Scope
) -> NumberOut:
    """Record that a recipient reported this caller ID as spam."""
    number = scope.get(PhoneNumber, number_id, label="Number")
    number_service.report_complaint(
        scope.db, number=number, actor_user_id=scope.user_id, note=data.note
    )
    scope.commit()
    return _to_out(scope, number)


@router.post("/{number_id}/attestation", response_model=NumberOut)
async def refresh_attestation(number_id: int, scope: SupervisorScope) -> NumberOut:
    """Ask the carrier for this number's STIR/SHAKEN standing."""
    number = scope.get(PhoneNumber, number_id, label="Number")
    level = await number_service.refresh_attestation(scope.db, number=number)
    scope.commit()
    if level is None:
        logger.info(
            "attestation_unavailable provider=%s number_id=%s",
            number.provider.value,
            number.id,
        )
    return _to_out(scope, number)


@router.post("/{number_id}/rotate", response_model=RotationResultOut)
async def rotate_number(
    number_id: int, scope: AdminScope, force: bool = False
) -> RotationResultOut:
    """Replace a caller ID.

    Without ``force`` this declines when the number has no evidence against it:
    "we have not measured this number" is not a reason to spend money replacing
    a working caller ID.
    """
    number = scope.get(PhoneNumber, number_id, label="Number")
    outcome = await number_service.rotate(
        scope.db, number=number, actor_user_id=scope.user_id, force=force
    )
    scope.commit()
    return RotationResultOut(**outcome.__dict__)


@router.delete("/{number_id}", response_model=Acknowledged)
async def release_number(number_id: int, scope: AdminScope) -> Acknowledged:
    """Give a number back to the carrier.

    Refused while the number is somebody's assigned caller ID, so releasing it
    cannot silently stop an agent being able to call.
    """
    number = scope.get(PhoneNumber, number_id, label="Number")
    if number.assigned_to_user_id is not None:
        raise ConflictError(
            "That number is assigned to an agent. Unassign it before releasing."
        )

    await number_service.release(scope.db, number=number, actor_user_id=scope.user_id)
    scope.commit()
    return Acknowledged(message=f"{number.phone_number} released back to the carrier.")

"""Call history and manual dialling."""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, or_, select

from app.core.deps import Scope
from app.core.errors import ConflictError, ValidationError
from app.core.phone import normalise_phone
from app.core.ratelimit import DIAL_PER_TENANT, limiter
from app.models.calling import Call, Campaign
from app.models.crm import Customer
from app.models.enums import CallOutcome, CallStatus, Provider
from app.models.tenancy import TenantSettings
from app.providers.base import AgentSpec
from app.providers.outcomes import describe
from app.providers.registry import configured_voice_providers
from app.schemas.common import Acknowledged, Page, PageParams
from app.schemas.models import CallDetailOut, CallOut, ManualCallRequest
from app.services import (
    calls as call_service,
    contacts as contact_service,
    dialer,
    handoffs as handoff_service,
    voices as voice_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/calls", tags=["calls"])


def _to_out(call: Call) -> CallOut:
    out = CallOut.model_validate(call)
    out.outcome_label = (
        describe(call.provider_ended_reason, duration_seconds=call.duration_seconds)
        if call.status.is_terminal
        else None
    )
    return out


@router.get("", response_model=Page[CallOut])
def list_calls(
    scope: Scope,
    params: Annotated[PageParams, Depends()],
    campaign_id: Optional[int] = None,
    contact_id: Optional[int] = None,
    outcome: Optional[CallOutcome] = None,
    status_filter: Optional[CallStatus] = Query(None, alias="status"),
    search: Optional[str] = Query(None, max_length=64),
) -> Page[CallOut]:
    query = scope.query(Call)

    if campaign_id is not None:
        query = query.where(Call.campaign_id == campaign_id)
    if contact_id is not None:
        query = query.where(Call.customer_id == contact_id)
    if outcome is not None:
        query = query.where(Call.outcome == outcome)
    if status_filter is not None:
        query = query.where(Call.status == status_filter)
    if search:
        term = f"%{search.strip()}%"
        query = query.where(or_(Call.to_number.like(term), Call.from_number.like(term)))

    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = (
        scope.db.execute(
            query.order_by(Call.created_at.desc(), Call.id.desc())
            .offset(params.offset)
            .limit(params.limit)
        )
        .scalars()
        .all()
    )
    return Page.of([_to_out(row) for row in rows], total=total, params=params)


@router.get("/{call_id}", response_model=CallDetailOut)
def get_call(call_id: int, scope: Scope) -> CallDetailOut:
    """Full call record, including transcript and recording."""
    call = scope.get(Call, call_id, label="Call")
    detail = CallDetailOut.model_validate(call)
    detail.outcome_label = (
        describe(call.provider_ended_reason, duration_seconds=call.duration_seconds)
        if call.status.is_terminal
        else None
    )
    return detail


@router.post("/{call_id}/sync", response_model=CallDetailOut)
async def sync_call(call_id: int, scope: Scope) -> CallDetailOut:
    """Pull the provider's current view of a call.

    Works for every provider: the previous endpoint authenticated with the
    tenant's Vapi key unconditionally, so SignalWire calls could never sync.
    """
    call = scope.get(Call, call_id, label="Call")
    await call_service.sync_call(scope.db, call=call)
    detail = CallDetailOut.model_validate(call)
    detail.outcome_label = describe(
        call.provider_ended_reason, duration_seconds=call.duration_seconds
    )
    return detail


@router.post("/{call_id}/cancel", response_model=Acknowledged)
async def cancel_call(call_id: int, scope: Scope) -> Acknowledged:
    from app.providers.registry import get_voice_provider

    call = scope.get(Call, call_id, label="Call")
    if call.status.is_terminal:
        raise ConflictError("That call has already ended.")
    if not call.provider_call_id:
        raise ConflictError("That call has not reached the provider yet.")

    provider = get_voice_provider(scope.db, scope.tenant_id, call.provider)
    cancelled = await provider.cancel_call(call.provider_call_id)
    if cancelled:
        call.status = CallStatus.CANCELLED
        call.outcome = CallOutcome.CANCELLED
        call_service.finalise(scope.db, call=call)
    scope.commit()

    return Acknowledged(
        ok=cancelled,
        message="Call cancelled." if cancelled else "The call had already connected.",
    )


@router.post("/dial", response_model=CallDetailOut, status_code=status.HTTP_201_CREATED)
async def manual_dial(data: ManualCallRequest, scope: Scope) -> CallDetailOut:
    """Place a single AI call.

    Runs the same suppression check the campaign dialer does: a number on the
    do-not-call list must not be reachable by going around the campaign.
    """
    limiter.check("dial", str(scope.tenant_id), DIAL_PER_TENANT)

    settings_row = scope.db.execute(
        scope.query(TenantSettings)
    ).scalar_one_or_none()

    provider = data.provider or _default_provider(scope, settings_row)
    available = configured_voice_providers(scope.db, scope.tenant_id)
    if provider not in available:
        raise ValidationError(
            f"{provider.value} is not configured for this organisation. "
            f"Available: {', '.join(p.value for p in available) or 'none'}."
        )

    contact = None
    if data.contact_id is not None:
        contact = scope.get(Customer, data.contact_id, label="Contact")
        destination = contact.phone_e164
        if not destination:
            raise ValidationError(
                "That contact's phone number could not be read, so it cannot be called."
            )
    else:
        region = data.country or contact_service.default_region_for_tenant(
            scope.db, scope.tenant_id
        )
        parsed = normalise_phone(data.phone, region)
        if not parsed.is_valid or not parsed.e164:
            raise ValidationError(parsed.error or "That is not a valid phone number.")
        destination = parsed.e164

    if dialer.is_suppressed(scope.db, tenant_id=scope.tenant_id, phone_e164=destination):
        raise ConflictError("That number is on your do-not-call list.")

    agent = _resolve_agent(scope, data, settings_row)
    if not agent.agent_id and not agent.prompt:
        raise ValidationError(
            "No agent is configured. Set an assistant or an agent prompt under Settings."
        )

    caller_id = None
    if provider is not Provider.VAPI:
        caller_id = dialer.select_caller_id(
            scope.db,
            tenant_id=scope.tenant_id,
            provider=provider,
            destination=destination,
        )
        if caller_id is None:
            raise ConflictError(
                "No healthy caller ID is available for that destination. "
                "Buy or assign a number under Phone Numbers."
            )

    call = call_service.create_call(
        scope.db,
        tenant_id=scope.tenant_id,
        provider=provider,
        to_number=destination,
        from_number=caller_id,
        customer=contact,
        initiated_by_user_id=scope.user_id,
    )

    caller_name = (
        contact.full_name
        if contact
        else f"{data.first_name or ''} {data.last_name or ''}".strip() or None
    )
    await call_service.place_call(
        scope.db,
        call=call,
        # Only the context differs from what was resolved above; rebuilding the
        # spec by hand is how a field added to it later gets silently dropped.
        agent=replace(
            agent, context={"contact_name": caller_name} if caller_name else {}
        ),
        billing_user_id=scope.user_id,
        from_number_id_override=(
            (settings_row.vapi_phone_number_id or "").strip() or None
            if settings_row and provider is Provider.VAPI
            else None
        ),
        caller_name=caller_name,
    )

    detail = CallDetailOut.model_validate(call)
    return detail


def _default_provider(scope: Scope, settings_row: Optional[TenantSettings]) -> Provider:
    configured = (settings_row.voice_ai_provider or "").strip().lower() if settings_row else ""
    if configured:
        try:
            return Provider(configured)
        except ValueError:
            pass
    available = configured_voice_providers(scope.db, scope.tenant_id)
    if not available:
        raise ValidationError(
            "No voice provider is configured. Add a Vapi API key under Settings, "
            "or ask an administrator to enable SignalWire."
        )
    return available[0]


def _resolve_agent(
    scope: Scope, data: ManualCallRequest, settings_row: Optional[TenantSettings]
) -> AgentSpec:
    prompt = (data.agent_prompt or "").strip()
    agent_id = (data.voice_agent_id or "").strip()
    if settings_row is not None:
        prompt = prompt or (settings_row.ai_agent_prompt or "").strip()
        agent_id = agent_id or (settings_row.vapi_assistant_id or "").strip()
    return AgentSpec(
        agent_id=agent_id or None,
        prompt=prompt or None,
        # A manual call belongs to no campaign, so the organisation default is
        # the only voice there is to fall back to.
        voice=voice_service.resolve_for_tenant(scope.db, scope.tenant_id),
        handoff=handoff_service.resolve_for_tenant(scope.db, scope.tenant_id),
    )

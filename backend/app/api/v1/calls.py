"""Call history and manual dialling."""
from __future__ import annotations

import logging
import re
import time
from dataclasses import replace
from typing import Annotated, Optional

import httpx
from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, select

from app.core.deps import Scope
from app.core.errors import ConflictError, NotFoundError, ProviderError, ValidationError
from app.core.phone import normalise_phone
from app.core.ratelimit import DIAL_PER_TENANT, limiter
from app.models.calling import Call, Campaign
from app.models.crm import Customer
from app.models.enums import CallDirection, CallKind, CallOutcome, CallStatus, Provider
from app.models.tenancy import TenantSettings
from app.providers.base import AgentSpec
from app.providers.outcomes import describe
from app.core.security import sign_expiring, verify_expiring
from app.db.session import get_db
from app.providers.registry import configured_voice_providers, get_voice_provider, platform_credentials
from app.providers.vapi import recording_url_from_call
from app.schemas.common import Acknowledged, Page, PageParams
from app.schemas.models import CallDetailOut, CallOut, HumanCallRequest, ManualCallRequest
from app.services import (
    calls as call_service,
    contacts as contact_service,
    dialer,
    human_calls,
    processes as process_service,
    handoffs as handoff_service,
    voices as voice_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/calls", tags=["calls"])
DbSession = Annotated[Session, Depends(get_db)]


RECORDING_LINK_TTL_SECONDS = 3600
_RANGE = re.compile(r"bytes=\d*-\d*")


def _present(call: Call, schema: type[CallOut] = CallOut) -> CallOut:
    """A call as the API returns it: outcome in words, recording reachable."""
    out = schema.model_validate(call)
    out.outcome_label = (
        describe(call.provider_ended_reason, duration_seconds=call.duration_seconds)
        if call.status.is_terminal
        else None
    )
    if isinstance(out, CallDetailOut):
        out.recording_url = _browser_recording_url(call)
    return out


def _stored_recording(call: Call) -> Optional[str]:
    """A recording the provider kept, whether or not a browser can fetch it."""
    if call.recording_url:
        return call.recording_url
    if call.provider is Provider.VAPI and isinstance(call.provider_payload, dict):
        return recording_url_from_call(call.provider_payload)
    return None


def _browser_recording_url(call: Call) -> Optional[str]:
    """The URL the player uses.

    Vapi and the human-call carrier both hold the file behind account
    credentials. The browser is given a short-lived signed link to this API,
    which fetches the audio. A provider URL the browser can already play is
    returned as stored.
    """
    if not _stored_recording(call):
        return None
    if call.provider is human_calls.CARRIER or call.provider is Provider.VAPI:
        expires_at = int(time.time()) + RECORDING_LINK_TTL_SECONDS
        signature = sign_expiring(f"call-recording:{call.id}", expires_at)
        return f"/api/v1/calls/{call.id}/recording?exp={expires_at}&sig={signature}"
    return call.recording_url


def _to_out(call: Call) -> CallOut:
    return _present(call)


@router.get("", response_model=Page[CallOut])
def list_calls(
    scope: Scope,
    params: Annotated[PageParams, Depends()],
    campaign_id: Optional[int] = None,
    contact_id: Optional[int] = None,
    outcome: Optional[CallOutcome] = None,
    status_filter: Optional[CallStatus] = Query(None, alias="status"),
    direction: Optional[CallDirection] = None,
    kind: Optional[CallKind] = None,
    search: Optional[str] = Query(None, max_length=64),
) -> Page[CallOut]:
    query = scope.query(Call)

    if direction is not None:
        query = query.where(Call.direction == direction)
    if kind is not None:
        query = query.where(Call.kind == kind)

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
    return _present(call, CallDetailOut)


@router.get("/{call_id}/recording")
async def stream_recording(
    call_id: int, exp: int, sig: str, request: Request, db: DbSession
) -> StreamingResponse:
    """Play a recording the browser cannot fetch itself.

    Reached with the signed, expiring link from the call detail rather than a
    bearer token, because the audio element sends none. The link names one
    call and expires; provider credentials never leave the server.
    """
    if not verify_expiring(f"call-recording:{call_id}", exp, sig):
        raise NotFoundError("Recording")
    call = db.get(Call, call_id)
    if call is None or not _stored_recording(call):
        raise NotFoundError("Recording")

    raw_range = request.headers.get("range")
    range_header = raw_range if raw_range and len(raw_range) <= 64 and _RANGE.fullmatch(raw_range) else None
    if call.provider is Provider.VAPI:
        client, upstream = await _open_vapi_recording(db, call, range_header)
    elif call.provider is human_calls.CARRIER:
        client, upstream = await _open_carrier_recording(call, range_header)
    else:
        raise NotFoundError("Recording")

    if upstream.status_code >= 400:
        await upstream.aclose()
        await client.aclose()
        raise NotFoundError("Recording")
    return _audio_response(client, upstream)


async def _open_vapi_recording(
    db: Session, call: Call, range_header: Optional[str]
) -> tuple[httpx.AsyncClient, httpx.Response]:
    if not call.provider_call_id:
        raise NotFoundError("Recording")
    try:
        provider = get_voice_provider(db, call.tenant_id, Provider.VAPI)
        return await provider.open_recording(call.provider_call_id, range_header=range_header)
    except ProviderError:
        logger.info("recording_unavailable call_id=%s provider=vapi", call.id)
        raise NotFoundError("Recording") from None


async def _open_carrier_recording(
    call: Call, range_header: Optional[str]
) -> tuple[httpx.AsyncClient, httpx.Response]:
    credentials = platform_credentials(human_calls.CARRIER)
    client = httpx.AsyncClient(
        auth=(credentials.account_sid or "", credentials.auth_token or ""), timeout=60
    )
    headers = {"Range": range_header} if range_header else None
    try:
        upstream = await client.send(
            client.build_request("GET", f"{call.recording_url}.mp3", headers=headers),
            stream=True,
        )
    except httpx.HTTPError:
        await client.aclose()
        logger.info("recording_unavailable call_id=%s provider=carrier", call.id)
        raise NotFoundError("Recording") from None
    return client, upstream


def _audio_response(client: httpx.AsyncClient, upstream: httpx.Response) -> StreamingResponse:
    async def body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    media_type = (upstream.headers.get("content-type") or "audio/wav").split(";", 1)[0].strip()
    if not media_type.startswith("audio/"):
        media_type = "audio/wav"
    headers = {"Cache-Control": "private, max-age=0"}
    for name in ("accept-ranges", "content-range", "content-length"):
        value = upstream.headers.get(name)
        if value:
            headers[name] = value
    return StreamingResponse(
        body(), status_code=upstream.status_code, media_type=media_type, headers=headers
    )


@router.post("/{call_id}/sync", response_model=CallDetailOut)
async def sync_call(call_id: int, scope: Scope) -> CallDetailOut:
    """Pull the provider's current view of a call.

    Works for every provider: the previous endpoint authenticated with the
    tenant's Vapi key unconditionally, so SignalWire calls could never sync.
    """
    call = scope.get(Call, call_id, label="Call")
    await call_service.sync_call(scope.db, call=call)
    return _present(call, CallDetailOut)


@router.post("/{call_id}/cancel", response_model=Acknowledged)
async def cancel_call(call_id: int, scope: Scope) -> Acknowledged:
    call = scope.get(Call, call_id, label="Call")
    if call.status.is_terminal:
        raise ConflictError("That call has already ended.")

    if call.kind is CallKind.HUMAN:
        # Both legs, whichever exist; a call whose customer was never dialled
        # is settled on the spot.
        cancelled = await human_calls.hang_up(scope.db, call=call)
        scope.commit()
        return Acknowledged(ok=True, message="Call ended." if cancelled else "Call cancelled.")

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


@router.post("/human", response_model=CallDetailOut, status_code=status.HTTP_201_CREATED)
async def human_dial(data: HumanCallRequest, scope: Scope) -> CallDetailOut:
    """Call someone yourself: your device rings first, then the customer.

    The same guards as an AI call — do-not-call list, rate limit, credit —
    because a person dialling is still the organisation dialling.
    """
    limiter.check("dial", str(scope.tenant_id), DIAL_PER_TENANT)

    contact = None
    if data.contact_id is not None:
        contact = scope.get(Customer, data.contact_id, label="Contact")
        destination = contact.phone_e164
        if not destination:
            raise ValidationError(
                "That contact's phone number could not be read, so it cannot be called."
            )
    else:
        region = data.country or contact_service.default_region_for_tenant(scope.db, scope.tenant_id)
        parsed = normalise_phone(data.phone, region)
        if not parsed.is_valid or not parsed.e164:
            raise ValidationError(parsed.error or "That is not a valid phone number.")
        destination = parsed.e164

    if dialer.is_suppressed(scope.db, tenant_id=scope.tenant_id, phone_e164=destination):
        raise ConflictError("That number is on your do-not-call list.")

    caller_id = human_calls.caller_id_for(
        scope.db, agent=scope.user, destination=destination, number_id=data.caller_id_number_id
    )
    call = await human_calls.start_outbound(
        scope.db,
        agent=scope.user,
        destination=destination,
        customer=contact,
        caller_id=caller_id,
        display_name=contact.full_name if contact else None,
        device=data.device,
    )
    return _present(call, CallDetailOut)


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
            "No agent is configured. Create a call process and choose it, or set a default one under Settings."
        )
    if provider is Provider.VAPI and not agent.agent_id:
        raise ConflictError(
            "That call process is not in Vapi yet. Open it under Call processes and press Sync to Vapi."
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
    call.process_id = agent.process_id

    caller_name = (
        contact.full_name
        if contact
        else f"{data.first_name or ''} {data.last_name or ''}".strip() or None
    )
    variables = process_service.variables_for_number(contact, destination)
    if not contact:
        variables.update(
            {key: value for key, value in (("first_name", data.first_name), ("last_name", data.last_name)) if value}
        )
    if caller_name:
        variables.setdefault("full_name", caller_name)
        variables["contact_name"] = caller_name
    await call_service.place_call(
        scope.db,
        call=call,
        # Only the context differs from what was resolved above; rebuilding the
        # spec by hand is how a field added to it later gets silently dropped.
        agent=replace(agent, context=variables),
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
    # A manual call belongs to no campaign, so the organisation's agent is the
    # whole answer, with the request's own prompt or assistant on top.
    return dialer.resolve_tenant_agent(
        scope.db,
        scope.tenant_id,
        prompt=data.agent_prompt,
        agent_id=data.voice_agent_id,
        process_id=data.process_id,
    )

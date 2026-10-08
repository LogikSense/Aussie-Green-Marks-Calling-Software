"""Campaigns and their leads.

The key behavioural change: a campaign now has a start control that actually
starts something. ``POST /campaigns/{id}/start`` moves it to ``running``, which
is the only state the dialer claims work from.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select

from app.core.deps import Scope, SupervisorScope
from app.core.errors import ConflictError, ValidationError
from app.models.calling import Call, Campaign, CampaignLead
from app.models.crm import Customer
from app.models.enums import CampaignStatus, LeadStatus, Provider, Role, TERMINAL_LEAD_STATUSES, WebhookEvent
from app.models.tenancy import AuditLog, User
from app.providers.registry import configured_voice_providers
from app.schemas.common import Acknowledged, Page, PageParams
from app.schemas.models import (
    AddLeadsRequest,
    AddLeadsResult,
    CampaignCreateRequest,
    CampaignOut,
    CampaignProgressOut,
    CampaignUpdateRequest,
    HandoffSettings,
    LeadOut,
    VoiceSettings,
)
from app.services import (
    processes as process_service,
    campaign_leads,
    events,
    handoffs as handoff_service,
    stats as stats_service,
    voices as voice_service,
)
from app.workers import dialer as dialer_worker

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


async def _checked_voice(
    scope: Scope, provider: Provider, choice: Optional[VoiceSettings]
) -> Optional[dict]:
    """Confirm a voice exists and this engine can speak it, before it is stored.

    Checked here rather than at dial time because the alternative is a campaign
    that saves cleanly, starts, and then fails on every lead with a provider
    error the operator cannot act on.
    """
    if choice is None:
        return None
    await voice_service.validate(
        scope.db, scope.tenant_id, provider=provider, choice=choice
    )
    return choice.model_dump(exclude_none=True)


def _checked_handoff(
    provider: Provider, choice: Optional[HandoffSettings]
) -> Optional[dict]:
    """A hand-off this engine can perform, as a document, or None."""
    if choice is None:
        return None
    return handoff_service.validate(provider=provider, choice=choice).model_dump(
        exclude_none=True
    )


def _with_progress(scope: Scope, campaign: Campaign) -> CampaignOut:
    """Progress is computed, never read from a stored column.

    ``calls_made`` and ``success_rate`` used to be columns written once at
    creation, so every campaign card reported 0% forever.
    """
    out = CampaignOut.model_validate(campaign)
    out.progress = CampaignProgressOut.model_validate(
        stats_service.campaign_progress(
            scope.db, tenant_id=scope.tenant_id, campaign_id=campaign.id
        )
    )
    return out


@router.get("", response_model=Page[CampaignOut])
def list_campaigns(
    scope: Scope,
    params: Annotated[PageParams, Depends()],
    status_filter: Optional[CampaignStatus] = Query(None, alias="status"),
) -> Page[CampaignOut]:
    query = scope.query(Campaign)
    if status_filter is not None:
        query = query.where(Campaign.status == status_filter)

    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = (
        scope.db.execute(
            query.order_by(Campaign.id.desc()).offset(params.offset).limit(params.limit)
        )
        .scalars()
        .all()
    )
    return Page.of([_with_progress(scope, row) for row in rows], total=total, params=params)


@router.get("/{campaign_id}", response_model=CampaignOut)
def get_campaign(campaign_id: int, scope: Scope) -> CampaignOut:
    return _with_progress(scope, scope.get(Campaign, campaign_id, label="Campaign"))


@router.post("", response_model=CampaignOut, status_code=status.HTTP_201_CREATED)
async def create_campaign(
    data: CampaignCreateRequest, scope: SupervisorScope
) -> CampaignOut:
    """Create a campaign as a draft.

    It does not dial until it is started, so building one is never a
    destructive act.
    """
    available = configured_voice_providers(scope.db, scope.tenant_id)
    if data.provider not in available:
        raise ValidationError(
            f"{data.provider.value} is not available for this organisation. "
            f"Configured: {', '.join(p.value for p in available) or 'none'}."
        )

    existing = scope.db.execute(
        scope.query(Campaign).where(Campaign.name == data.name.strip())
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("A campaign with that name already exists.")

    voice = await _checked_voice(scope, data.provider, data.voice_settings)
    handoff = _checked_handoff(data.provider, data.handoff_settings)
    if data.process_id is not None:
        process_service.get(scope.db, scope.tenant_id, data.process_id)

    campaign = Campaign(
        name=data.name.strip(),
        description=data.description,
        provider=data.provider,
        process_id=data.process_id,
        voice_agent_id=data.voice_agent_id,
        agent_prompt=data.agent_prompt,
        status=CampaignStatus.DRAFT,
        created_by_user_id=scope.user_id,
        max_concurrent_calls=data.max_concurrent_calls,
        calls_per_minute=data.calls_per_minute,
        max_attempts=data.max_attempts,
        retry_backoff_minutes=data.retry_backoff_minutes,
        calling_window_start=data.calling_window_start,
        calling_window_end=data.calling_window_end,
        calling_days=data.calling_days,
        default_timezone=data.default_timezone,
        voice_settings=voice,
        handoff_settings=handoff,
    )
    scope.add(campaign)
    scope.db.flush()
    await handoff_service.sync_engine(scope.db, campaign)
    scope.commit()
    return _with_progress(scope, campaign)


@router.patch("/{campaign_id}", response_model=CampaignOut)
async def update_campaign(
    campaign_id: int, data: CampaignUpdateRequest, scope: SupervisorScope
) -> CampaignOut:
    campaign = scope.get(Campaign, campaign_id, label="Campaign")
    payload = data.model_dump(exclude_unset=True)

    # Sent explicitly as null, this clears the campaign's own choice and falls
    # the campaign back to the organisation default — distinct from omitting
    # the field, which leaves the current choice alone.
    if "voice_settings" in payload:
        payload["voice_settings"] = await _checked_voice(
            scope, campaign.provider, data.voice_settings
        )
        campaign.voice_settings = payload.pop("voice_settings")

    if "process_id" in payload:
        process_id = payload.pop("process_id")
        if process_id is not None:
            process_service.get(scope.db, scope.tenant_id, process_id)
        campaign.process_id = process_id

    handoff_changed = "handoff_settings" in payload
    if handoff_changed:
        payload.pop("handoff_settings")
        campaign.handoff_settings = _checked_handoff(campaign.provider, data.handoff_settings)

    # Reassigning who a campaign bills is an administrator's decision, and the
    # new owner must belong to this organisation.
    if (owner_id := payload.pop("created_by_user_id", None)) is not None:
        scope.require(Role.ADMIN)
        scope.get(User, owner_id, label="User")
        campaign.created_by_user_id = owner_id

    for field, value in payload.items():
        if value is not None:
            setattr(campaign, field, value)

    if campaign.calling_window_start == campaign.calling_window_end:
        raise ValidationError("The calling window must be longer than zero minutes.")

    # The assistant a Vapi campaign uses may have changed too, so a change to
    # either the destinations or the assistant re-syncs the engine.
    if handoff_changed or "voice_agent_id" in payload:
        scope.db.flush()
        await handoff_service.sync_engine(scope.db, campaign)

    scope.commit()
    return _with_progress(scope, campaign)


# -------------------------------------------------------------------- control
@router.post("/{campaign_id}/start", response_model=CampaignOut)
def start_campaign(campaign_id: int, scope: SupervisorScope) -> CampaignOut:
    """Begin dialling.

    Refuses when the campaign cannot actually place a call, rather than moving
    to "running" and silently doing nothing — which is how the previous
    behaviour looked from the outside.
    """
    campaign = scope.get(Campaign, campaign_id, label="Campaign")

    if campaign.status is CampaignStatus.RUNNING:
        return _with_progress(scope, campaign)
    if campaign.status is CampaignStatus.ARCHIVED:
        raise ConflictError("This campaign is archived.")

    pending = scope.db.execute(
        select(func.count(CampaignLead.id)).where(
            CampaignLead.campaign_id == campaign.id,
            CampaignLead.status.notin_([s for s in TERMINAL_LEAD_STATUSES]),
        )
    ).scalar_one()
    if not pending:
        raise ConflictError(
            "This campaign has no contacts left to call. Add leads before starting it."
        )

    process = (
        process_service.get(scope.db, scope.tenant_id, campaign.process_id)
        if campaign.process_id is not None
        else None
    )
    if process is None and not campaign.voice_agent_id and not (campaign.agent_prompt or "").strip():
        process = process_service.default_for(scope.db, scope.tenant_id)
        if process is None:
            raise ConflictError(
                "This campaign has no call process. Choose one for it, or set a default under Settings."
            )
    if process is not None:
        process_service.require_ready(process, campaign.provider)
    if campaign.created_by_user_id is None:
        raise ConflictError("This campaign has no owner to bill. Reassign it first.")

    campaign.status = CampaignStatus.RUNNING
    scope.db.flush()
    events.emit(
        scope.db, tenant_id=scope.tenant_id, event=WebhookEvent.CAMPAIGN_STARTED,
        data=events.as_json(CampaignOut.model_validate(campaign)),
    )
    campaign.starts_at = campaign.starts_at or datetime.now(timezone.utc)
    campaign.completed_at = None
    scope.db.add(
        AuditLog(
            tenant_id=scope.tenant_id,
            actor_user_id=scope.user_id,
            action="CAMPAIGN_STARTED",
            entity_type="campaign",
            entity_id=str(campaign.id),
            detail={"pending_leads": int(pending)},
        )
    )
    scope.commit()

    # Nudge this process's worker so the first call goes out now rather than
    # after the idle backoff. Other instances still pick the campaign up on
    # their next poll, so nothing depends on this having worked.
    woken = dialer_worker.request_pass()
    logger.info(
        "campaign_started tenant_id=%s campaign_id=%s pending=%s woke_local_worker=%s",
        scope.tenant_id,
        campaign.id,
        pending,
        woken,
    )
    return _with_progress(scope, campaign)


@router.post("/{campaign_id}/pause", response_model=CampaignOut)
def pause_campaign(campaign_id: int, scope: SupervisorScope) -> CampaignOut:
    """Stop claiming new leads.

    Calls already in flight are left to finish; cutting them off mid-sentence
    would be worse for the person on the other end than letting them complete.
    """
    campaign = scope.get(Campaign, campaign_id, label="Campaign")
    campaign.status = CampaignStatus.PAUSED
    scope.db.add(
        AuditLog(
            tenant_id=scope.tenant_id,
            actor_user_id=scope.user_id,
            action="CAMPAIGN_PAUSED",
            entity_type="campaign",
            entity_id=str(campaign.id),
        )
    )
    scope.db.flush()
    events.emit(
        scope.db, tenant_id=scope.tenant_id, event=WebhookEvent.CAMPAIGN_PAUSED,
        data=events.as_json(CampaignOut.model_validate(campaign)),
    )
    scope.commit()
    return _with_progress(scope, campaign)


@router.post("/{campaign_id}/archive", response_model=Acknowledged)
def archive_campaign(campaign_id: int, scope: SupervisorScope) -> Acknowledged:
    campaign = scope.get(Campaign, campaign_id, label="Campaign")
    campaign.status = CampaignStatus.ARCHIVED
    scope.db.execute(
        CampaignLead.__table__.update()
        .where(
            CampaignLead.campaign_id == campaign.id,
            CampaignLead.status.notin_([s for s in TERMINAL_LEAD_STATUSES]),
        )
        .values(status=LeadStatus.CANCELLED, status_reason="Campaign archived.")
    )
    scope.commit()
    return Acknowledged(message="Campaign archived and its remaining leads cancelled.")


# ---------------------------------------------------------------------- leads
@router.get("/{campaign_id}/leads", response_model=Page[LeadOut])
def list_leads(
    campaign_id: int,
    scope: Scope,
    params: Annotated[PageParams, Depends()],
    status_filter: Optional[LeadStatus] = Query(None, alias="status"),
) -> Page[LeadOut]:
    scope.get(Campaign, campaign_id, label="Campaign")

    query = scope.query(CampaignLead).where(CampaignLead.campaign_id == campaign_id)
    if status_filter is not None:
        query = query.where(CampaignLead.status == status_filter)

    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = (
        scope.db.execute(
            query.order_by(CampaignLead.id).offset(params.offset).limit(params.limit)
        )
        .scalars()
        .all()
    )
    return Page.of(
        [LeadOut.model_validate(row) for row in rows], total=total, params=params
    )


@router.post("/{campaign_id}/leads", response_model=AddLeadsResult)
def add_leads(campaign_id: int, data: AddLeadsRequest, scope: SupervisorScope) -> AddLeadsResult:
    """Add contacts to a campaign.

    Contacts whose number could not be parsed are reported rather than added:
    a lead the dialer can never call is not progress.
    """
    campaign = scope.get(Campaign, campaign_id, label="Campaign")

    query = scope.query(Customer)
    if data.contact_ids:
        query = query.where(Customer.id.in_(data.contact_ids[:10_000]))
    elif not data.all_contacts:
        raise ValidationError("Choose contacts to add, or select all contacts.")

    candidates = scope.db.execute(query).scalars().all()
    result = campaign_leads.add_contacts(scope.db, campaign=campaign, customers=candidates)
    scope.commit()
    return result


@router.delete("/{campaign_id}/leads/{lead_id}", response_model=Acknowledged)
def remove_lead(campaign_id: int, lead_id: int, scope: SupervisorScope) -> Acknowledged:
    lead = scope.get(CampaignLead, lead_id, label="Lead")
    if lead.campaign_id != campaign_id:
        raise ValidationError("That lead does not belong to this campaign.")
    if lead.status is LeadStatus.DIALING:
        raise ConflictError("That contact is being called right now.")

    lead.status = LeadStatus.CANCELLED
    lead.status_reason = "Removed from the campaign."
    lead.next_attempt_at = None
    scope.commit()
    return Acknowledged(message="Lead removed from the campaign.")

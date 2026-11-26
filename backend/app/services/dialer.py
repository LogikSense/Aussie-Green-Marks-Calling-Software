"""The campaign execution engine.

FAB-07 in the audit: campaigns could be created and leads attached, but nothing
in the backend ever dialled them. A grep for ``BackgroundTasks``, Celery,
APScheduler, cron or ``asyncio.create_task`` returned nothing. This module is
what was missing.

Design constraints that shaped it:

* **Safe to run on many instances.** Leads are claimed with ``SELECT … FOR
  UPDATE SKIP LOCKED``, so two workers never dial the same contact. A crashed
  worker's claim expires on a lease, so its leads are picked up rather than
  stranded.
* **Lawful by construction.** Every attempt passes a suppression check and a
  calling-window check in the *recipient's* local time. These are not advisory
  settings the operator can forget; a lead that fails them is not dialled.
* **Paced.** Concurrency and calls-per-minute are enforced per campaign, so a
  campaign cannot exhaust the carrier's rate limits or the tenant's balance in
  one burst.
* **Nothing dials itself on deploy.** Only campaigns an operator has explicitly
  set to ``running`` are claimed from.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from typing import Iterable, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import phonenumbers
from phonenumbers import timezone as phone_timezone
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.errors import PaymentRequiredError, ProviderError
from app.models.calling import Call, Campaign, CampaignLead
from app.models.crm import Customer, Suppression
from app.models.enums import (
    WebhookEvent,
    CallStatus,
    CampaignStatus,
    HealthStatus,
    LeadStatus,
    NumberAssignment,
    NumberStatus,
    Provider,
)
from app.models.telephony import PhoneNumber
from app.models.tenancy import TenantSettings
from app.providers.base import AgentSpec
from app.schemas.models import CampaignOut
from app.services import (
    processes as process_service,
    billing,
    calls as call_service,
    events,
    handoffs as handoff_service,
    voices as voice_service,
)

logger = logging.getLogger(__name__)

#: How long a worker's claim on a lead is honoured before another worker may
#: take it. Longer than the slowest provider dial, short enough that a crashed
#: worker does not hold work for a whole campaign.
CLAIM_LEASE_SECONDS = 180

#: Health floor for choosing a caller ID. A number below this is not used for
#: new calls even if it is the only match for the destination region.
MIN_CALLER_ID_HEALTH = 40


class SkipReason:
    """Why a claimed lead was not dialled. Stored on the lead so an operator
    can see what happened rather than watching a lead sit at "pending"."""

    NO_PHONE = "The contact has no valid phone number."
    SUPPRESSED = "This number is on your do-not-call list."
    OUTSIDE_WINDOW = "Outside the campaign's calling hours for this contact."
    NO_CALLER_ID = "No healthy caller ID is available for this destination."
    NO_CREDIT = "Not enough credit to place the call."
    NO_AGENT = "The campaign has no agent configured."
    NO_CALLING_DAYS = (
        "The campaign has no calling days selected, so no contact can be called."
    )


@dataclass
class DialResult:
    claimed: int = 0
    dialled: int = 0
    skipped: int = 0
    failed: int = 0

    def __iadd__(self, other: "DialResult") -> "DialResult":
        self.claimed += other.claimed
        self.dialled += other.dialled
        self.skipped += other.skipped
        self.failed += other.failed
        return self


# ------------------------------------------------------------ calling window
def contact_timezone(customer: Customer, campaign: Campaign) -> ZoneInfo:
    """The recipient's local timezone.

    Preference order: a timezone stored on the contact, then the zone
    libphonenumber associates with their number, then the campaign default.
    Deriving it from the number is what makes the calling window meaningful for
    an imported list that carries no timezone column — the alternative is
    applying the operator's own hours to someone eight zones away.
    """
    for candidate in (customer.timezone, _timezone_from_number(customer.phone_e164)):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    try:
        return ZoneInfo(campaign.default_timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _timezone_from_number(e164: Optional[str]) -> Optional[str]:
    if not e164:
        return None
    try:
        zones = phone_timezone.time_zones_for_number(phonenumbers.parse(e164, None))
    except Exception:
        return None
    # A number can map to several zones (the US in particular); the first is
    # the most populous and is a better guess than the operator's own zone.
    for zone in zones:
        if zone and zone != "Etc/Unknown":
            return zone
    return None


#: Used only when a campaign has never had its days configured — a row
#: migrated from the old schema, which had no such column.
DEFAULT_CALLING_DAYS = (1, 2, 3, 4, 5)


def calling_days(campaign: Campaign) -> list[int]:
    """Which weekdays this campaign may dial on.

    ``None`` means the days were never configured and falls back to weekdays.
    An **empty list** means every day was deliberately switched off, and must
    stay empty. The previous ``campaign.calling_days or [1, 2, 3, 4, 5]`` read
    the two as the same thing, so clearing every day in the interface turned a
    campaign that should never dial into one that dialled Monday to Friday —
    people called on a campaign an operator had switched off.
    """
    if campaign.calling_days is None:
        return list(DEFAULT_CALLING_DAYS)
    return [int(day) for day in campaign.calling_days]


def within_calling_window(
    campaign: Campaign, customer: Customer, *, now: Optional[datetime] = None
) -> bool:
    """Is it an acceptable local time to call this contact?"""
    moment = (now or datetime.now(timezone.utc)).astimezone(
        contact_timezone(customer, campaign)
    )

    allowed_days = calling_days(campaign)
    if moment.isoweekday() not in allowed_days:
        return False

    start, end = campaign.calling_window_start, campaign.calling_window_end
    local = moment.time()
    if start <= end:
        return start <= local < end
    # A window that crosses midnight (rare, but expressible).
    return local >= start or local < end


def next_window_opening(
    campaign: Campaign, customer: Customer, *, now: Optional[datetime] = None
) -> datetime:
    """When this contact may next be called, in UTC.

    Used to schedule the lead rather than re-checking it every poll, which
    would otherwise spin the worker on contacts it cannot call for hours.
    """
    zone = contact_timezone(customer, campaign)
    moment = (now or datetime.now(timezone.utc)).astimezone(zone)
    allowed_days = calling_days(campaign)
    if not allowed_days:
        # No day will ever open. Re-checked tomorrow rather than never, so the
        # lead resumes on its own if a day is switched back on.
        return (moment + timedelta(days=1)).astimezone(timezone.utc)

    for offset in range(0, 8):
        day = (moment + timedelta(days=offset)).date()
        candidate_day = datetime.combine(day, campaign.calling_window_start, tzinfo=zone)
        if candidate_day.isoweekday() not in allowed_days:
            continue
        if candidate_day > moment:
            return candidate_day.astimezone(timezone.utc)
        # Today's window may still be open later today only if we are before it.
        if offset == 0 and moment.time() < campaign.calling_window_start:
            return candidate_day.astimezone(timezone.utc)
    return (moment + timedelta(days=1)).astimezone(timezone.utc)


# ------------------------------------------------------------ caller-ID choice
def select_caller_id(
    db: Session,
    *,
    tenant_id: int,
    provider: Optional[Provider] = None,
    destination: str,
    bridged_only: bool = False,
    for_user_id: Optional[int] = None,
) -> Optional[PhoneNumber]:
    """Choose which of the tenant's numbers to call from.

    Ranked on evidence, not on a hardcoded preference:

    1. Same country as the destination — local presence measurably lifts answer
       rates, and an international caller ID is more likely to be filtered.
    2. Healthier numbers first, with unscored numbers treated as mid-ranked
       rather than best: a new number is not proven good, only unproven.
    3. Least recently used, which spreads volume rather than burning one number.

    ``provider`` narrows to one carrier, for engines that can only dial from
    their own inventory. ``bridged_only`` instead selects any number the voice
    engine has been taught to dial through a bought-in trunk, whichever carrier
    sold it — which is what makes rotation possible on an engine that addresses
    numbers by its own identifier.

    ``for_user_id`` is a person making a call themselves: their own assigned
    numbers join the pool and rank first, because a customer who calls that
    number back reaches them — the opposite of why a person's number is kept
    out of the AI pool.
    """
    destination_country = _country_of(destination)

    conditions = [
        PhoneNumber.tenant_id == tenant_id,
        PhoneNumber.status == NumberStatus.ACTIVE,
        PhoneNumber.is_spare.is_(False),
        # The AI pool: numbers assigned to AI agents, and numbers assigned to
        # nobody. Never a person's number — a customer rung by the AI from the
        # number they then call back to reach that person is the confusion
        # this line exists to prevent. Previously every active number was in
        # the pool, an agent's softphone number included.
        or_(
            PhoneNumber.assignment_type == NumberAssignment.AI.value,
            PhoneNumber.assigned_to_user_id.is_(None),
            *([PhoneNumber.assigned_to_user_id == for_user_id] if for_user_id is not None else []),
        ),
        or_(
            PhoneNumber.health_score.is_(None),
            PhoneNumber.health_score >= MIN_CALLER_ID_HEALTH,
        ),
    ]
    if provider is not None:
        conditions.append(PhoneNumber.provider == provider)
    if bridged_only:
        conditions.append(PhoneNumber.voice_engine_number_id.isnot(None))

    candidates: Sequence[PhoneNumber] = (
        db.execute(select(PhoneNumber).where(*conditions)).scalars().all()
    )
    if not candidates:
        return None

    last_used = _last_used_at(db, [number.id for number in candidates])

    def rank(number: PhoneNumber) -> tuple:
        own = 0 if (for_user_id is not None and number.assigned_to_user_id == for_user_id) else 1
        local_match = 0 if (destination_country and number.country == destination_country) else 1
        # None sorts as 60: unproven, below a measured healthy number and above
        # a measured poor one.
        health = number.health_score if number.health_score is not None else 60
        return (
            own,
            local_match,
            -health,
            last_used.get(number.id) or datetime.min.replace(tzinfo=timezone.utc),
            number.id,
        )

    return sorted(candidates, key=rank)[0]


def _country_of(e164: str) -> Optional[str]:
    try:
        return phonenumbers.region_code_for_number(phonenumbers.parse(e164, None))
    except Exception:
        return None


def _last_used_at(db: Session, number_ids: Sequence[int]) -> dict[int, datetime]:
    if not number_ids:
        return {}
    rows = db.execute(
        select(Call.from_number_id, func.max(Call.created_at))
        .where(Call.from_number_id.in_(number_ids))
        .group_by(Call.from_number_id)
    ).all()
    return {row[0]: row[1] for row in rows if row[0] is not None}


# ------------------------------------------------------------------- claiming
def claim_leads(db: Session, *, worker_id: str, limit: int) -> list[CampaignLead]:
    """Take exclusive ownership of up to ``limit`` due leads.

    ``FOR UPDATE SKIP LOCKED`` is what makes this safe to run on every API
    instance simultaneously: a row another worker holds is stepped over rather
    than waited on.
    """
    now = datetime.now(timezone.utc)
    lease_cutoff = now - timedelta(seconds=CLAIM_LEASE_SECONDS)

    running = select(Campaign.id).where(Campaign.status == CampaignStatus.RUNNING)

    statement = (
        select(CampaignLead)
        .where(
            CampaignLead.campaign_id.in_(running),
            or_(
                CampaignLead.next_attempt_at.is_(None),
                CampaignLead.next_attempt_at <= now,
            ),
            or_(
                # Due and unclaimed.
                and_(
                    CampaignLead.status.in_([LeadStatus.PENDING, LeadStatus.QUEUED]),
                    or_(
                        CampaignLead.claimed_at.is_(None),
                        CampaignLead.claimed_at < lease_cutoff,
                    ),
                ),
                # Left DIALING by a worker that died mid-pass. Without this the
                # lease is never honoured and the lead is stranded for good,
                # because a crashed worker never moves it back to PENDING.
                and_(
                    CampaignLead.status == LeadStatus.DIALING,
                    CampaignLead.claimed_at.is_not(None),
                    CampaignLead.claimed_at < lease_cutoff,
                ),
            ),
        )
        .order_by(CampaignLead.next_attempt_at.nulls_first(), CampaignLead.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )

    leads = list(db.execute(statement).scalars().all())
    for lead in leads:
        lead.status = LeadStatus.DIALING
        lead.claimed_at = now
        lead.claimed_by = worker_id
    db.commit()
    return leads


def release_lead(
    db: Session,
    lead: CampaignLead,
    *,
    status: LeadStatus,
    reason: Optional[str] = None,
    retry_at: Optional[datetime] = None,
) -> None:
    lead.status = status
    lead.status_reason = reason
    lead.next_attempt_at = retry_at
    lead.claimed_at = None
    lead.claimed_by = None
    db.flush()


# --------------------------------------------------------------- eligibility
def is_suppressed(db: Session, *, tenant_id: int, phone_e164: str) -> bool:
    now = datetime.now(timezone.utc)
    return (
        db.execute(
            select(Suppression.id).where(
                Suppression.tenant_id == tenant_id,
                Suppression.phone_e164 == phone_e164,
                or_(Suppression.expires_at.is_(None), Suppression.expires_at > now),
            )
        ).first()
        is not None
    )


def active_call_count(db: Session, campaign_id: int) -> int:
    return int(
        db.execute(
            select(func.count(Call.id)).where(
                Call.campaign_id == campaign_id,
                Call.status.in_(
                    [CallStatus.QUEUED, CallStatus.RINGING, CallStatus.IN_PROGRESS]
                ),
            )
        ).scalar_one()
        or 0
    )


def calls_in_last_minute(db: Session, campaign_id: int) -> int:
    since = datetime.now(timezone.utc) - timedelta(seconds=60)
    return int(
        db.execute(
            select(func.count(Call.id)).where(
                Call.campaign_id == campaign_id, Call.created_at >= since
            )
        ).scalar_one()
        or 0
    )


def pacing_allowance(db: Session, campaign: Campaign) -> int:
    """How many more calls this campaign may start right now."""
    concurrency_headroom = campaign.max_concurrent_calls - active_call_count(db, campaign.id)
    rate_headroom = campaign.calls_per_minute - calls_in_last_minute(db, campaign.id)
    return max(0, min(concurrency_headroom, rate_headroom))


def resolve_tenant_agent(
    db: Session,
    tenant_id: int,
    *,
    prompt: Optional[str] = None,
    agent_id: Optional[str] = None,
    process_id: Optional[int] = None,
) -> AgentSpec:
    """The agent for a call outside a campaign: a single call or an inbound one.

    In order: the process chosen for it; a prompt or assistant given
    explicitly; the organisation's default process; and last, the prompt and
    assistant entered under Settings before processes existed. One resolver
    for every way a call can start, so an inbound caller meets the same agent
    as an outbound one.
    """
    if process_id is not None or not ((prompt or "").strip() or (agent_id or "").strip()):
        process = process_service.resolve(db, tenant_id, process_id=process_id)
        if process is not None:
            return process_service.agent_for(db, process)

    settings_row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()

    resolved_prompt = (prompt or "").strip()
    if not resolved_prompt and settings_row is not None:
        resolved_prompt = (settings_row.ai_agent_prompt or "").strip()

    resolved_agent_id = (agent_id or "").strip() or None
    if not resolved_agent_id and settings_row is not None:
        resolved_agent_id = (settings_row.vapi_assistant_id or "").strip() or None

    return AgentSpec(
        agent_id=resolved_agent_id,
        prompt=resolved_prompt or None,
        voice=voice_service.resolve_for_tenant(db, tenant_id),
        handoff=handoff_service.resolve_for_tenant(db, tenant_id),
    )


def resolve_agent(db: Session, campaign: Campaign) -> AgentSpec:
    """What should answer a campaign's calls.

    The campaign's process; else, for a campaign configured field by field
    before processes existed, those fields over the organisation's agent.
    """
    if campaign.process_id is not None:
        return process_service.agent_for(db, process_service.get(db, campaign.tenant_id, campaign.process_id))
    configured_by_hand = any(
        (campaign.agent_prompt, campaign.voice_agent_id, campaign.voice_settings, campaign.handoff_settings)
    )
    if not configured_by_hand:
        return resolve_tenant_agent(db, campaign.tenant_id)
    base = resolve_tenant_agent(
        db, campaign.tenant_id, prompt=campaign.agent_prompt, agent_id=campaign.voice_agent_id
    )
    # The campaign's own voice and hand-offs win where it has them.
    return replace(
        base,
        voice=voice_service.resolve(db, campaign),
        handoff=handoff_service.resolve(db, campaign),
    )


def provider_number_id(
    db: Session, campaign: Campaign, caller_id: Optional[PhoneNumber] = None
) -> Optional[str]:
    """Vapi addresses numbers by its own id rather than by E.164.

    The chosen caller ID wins when it carries one, so the rotation actually
    decides what the recipient sees. The organisation-wide setting is the
    fallback, for numbers Vapi itself owns and this platform has no row for.
    """
    if campaign.provider is not Provider.VAPI:
        return None
    if caller_id is not None and caller_id.voice_engine_number_id:
        return caller_id.voice_engine_number_id
    settings_row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == campaign.tenant_id)
    ).scalar_one_or_none()
    return (settings_row.vapi_phone_number_id or "").strip() or None if settings_row else None


# --------------------------------------------------------------------- dialing
async def dial_lead(db: Session, *, lead: CampaignLead, campaign: Campaign) -> bool:
    """Attempt one lead. Returns True when a call was actually placed.

    Every early return leaves the lead in a state that explains itself, so a
    campaign that is not progressing can be diagnosed from the lead list rather
    than from the logs.
    """
    customer = db.get(Customer, lead.customer_id)
    if customer is None:
        release_lead(db, lead, status=LeadStatus.FAILED, reason="The contact was deleted.")
        return False

    if not customer.phone_e164:
        release_lead(
            db, lead, status=LeadStatus.FAILED, reason=SkipReason.NO_PHONE
        )
        return False

    if is_suppressed(db, tenant_id=campaign.tenant_id, phone_e164=customer.phone_e164):
        release_lead(db, lead, status=LeadStatus.SUPPRESSED, reason=SkipReason.SUPPRESSED)
        return False

    if not within_calling_window(campaign, customer):
        release_lead(
            db,
            lead,
            status=LeadStatus.PENDING,
            # A campaign with no days at all is a configuration mistake, not a
            # contact who is asleep; saying which one it is saves the operator
            # waiting for a window that is never going to open.
            reason=(
                SkipReason.OUTSIDE_WINDOW
                if calling_days(campaign)
                else SkipReason.NO_CALLING_DAYS
            ),
            retry_at=next_window_opening(campaign, customer),
        )
        return False

    agent = resolve_agent(db, campaign)
    # A Vapi call runs a hosted assistant; a process not yet synced to Vapi has
    # none, and dialling would only fail at the engine.
    needs_assistant = campaign.provider is Provider.VAPI
    if (needs_assistant and not agent.agent_id) or (not agent.agent_id and not agent.prompt):
        release_lead(db, lead, status=LeadStatus.PENDING, reason=SkipReason.NO_AGENT)
        return False

    # An engine that owns its numbers is asked for one of its own. An engine
    # dialling over a bought-in trunk is asked for any number that has been
    # bridged to it — so a Crazytel DID rotates like any other caller ID.
    # Before this, Vapi campaigns skipped the choice entirely and always dialled
    # from one organisation-wide number, which left the reputation engine with
    # nothing to act on.
    if campaign.provider is Provider.VAPI:
        caller_id = select_caller_id(
            db, tenant_id=campaign.tenant_id, destination=customer.phone_e164,
            bridged_only=True,
        )
        # No bridged number is not a failure: the organisation may be using
        # numbers the engine itself owns, addressed once in its settings.
        if caller_id is None and provider_number_id(db, campaign) is None:
            release_lead(db, lead, status=LeadStatus.PENDING, reason=SkipReason.NO_CALLER_ID)
            return False
    else:
        caller_id = select_caller_id(
            db,
            tenant_id=campaign.tenant_id,
            provider=campaign.provider,
            destination=customer.phone_e164,
        )
        if caller_id is None:
            release_lead(db, lead, status=LeadStatus.PENDING, reason=SkipReason.NO_CALLER_ID)
            return False

    billing_user_id = campaign.created_by_user_id
    if billing_user_id is None:
        release_lead(
            db,
            lead,
            status=LeadStatus.PENDING,
            reason="The campaign has no owner to bill. Reassign it.",
        )
        return False

    call = call_service.create_call(
        db,
        tenant_id=campaign.tenant_id,
        provider=campaign.provider,
        to_number=customer.phone_e164,
        from_number=caller_id,
        customer=customer,
        campaign=campaign,
        lead=lead,
        initiated_by_user_id=billing_user_id,
    )
    call.process_id = agent.process_id

    lead.attempt_count += 1
    lead.last_attempt_at = datetime.now(timezone.utc)
    db.flush()

    try:
        await call_service.place_call(
            db,
            call=call,
            # Only the context differs from what was resolved above. Rebuilding
            # the spec by hand is how a field added to it later gets silently
            # dropped — which is exactly what happened to the campaign's chosen
            # voice: resolve_agent set it and this call threw it away.
            agent=replace(agent, context=process_service.variables_for_number(customer, customer.phone_e164, campaign=campaign)),
            billing_user_id=billing_user_id,
            from_number_id_override=provider_number_id(db, campaign, caller_id),
            caller_name=customer.full_name or None,
        )
    except PaymentRequiredError as exc:
        release_lead(
            db, lead, status=LeadStatus.PENDING, reason=SkipReason.NO_CREDIT,
            retry_at=datetime.now(timezone.utc) + timedelta(minutes=30),
        )
        db.commit()
        logger.warning("dial_skipped_no_credit campaign_id=%s", campaign.id)
        return False
    except ProviderError as exc:
        release_lead(
            db,
            lead,
            status=LeadStatus.PENDING,
            reason=exc.message,
            retry_at=datetime.now(timezone.utc) + timedelta(minutes=campaign.retry_backoff_minutes),
        )
        db.commit()
        return False

    # The lead stays claimed until the provider reports the call ended; the
    # webhook path releases it through calls.finalise().
    lead.status = LeadStatus.DIALING
    lead.status_reason = None
    db.commit()
    return True


async def run_once(db: Session, *, worker_id: str, batch_size: int) -> DialResult:
    """One pass of the dialer. Safe to call concurrently on many instances."""
    result = DialResult()

    leads = claim_leads(db, worker_id=worker_id, limit=batch_size)
    result.claimed = len(leads)
    if not leads:
        # A campaign whose last lead finished has no work to claim, so this is
        # exactly the pass that must notice it is done. Checking only after
        # dialling would leave such a campaign "running" for ever.
        _complete_finished_campaigns(db)
        return result

    # Group by campaign so pacing is evaluated once per campaign, not per lead.
    by_campaign: dict[int, list[CampaignLead]] = {}
    for lead in leads:
        by_campaign.setdefault(lead.campaign_id, []).append(lead)

    for campaign_id, campaign_leads in by_campaign.items():
        campaign = db.get(Campaign, campaign_id)
        if campaign is None or campaign.status is not CampaignStatus.RUNNING:
            for lead in campaign_leads:
                release_lead(db, lead, status=LeadStatus.PENDING, reason="Campaign is not running.")
            db.commit()
            result.skipped += len(campaign_leads)
            continue

        allowance = pacing_allowance(db, campaign)
        for index, lead in enumerate(campaign_leads):
            if index >= allowance:
                # Over the pacing limit: hand the lead straight back so another
                # pass picks it up, rather than queuing it behind a sleep.
                release_lead(db, lead, status=LeadStatus.PENDING, reason=None)
                db.commit()
                result.skipped += 1
                continue
            try:
                if await dial_lead(db, lead=lead, campaign=campaign):
                    result.dialled += 1
                else:
                    result.skipped += 1
                # Commit per lead, not per pass: a failure partway through must
                # not discard the decisions already made, and must never leave
                # a lead claimed with no record of why it was skipped.
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("dial_failed lead_id=%s", lead.id)
                release_lead(
                    db,
                    lead,
                    status=LeadStatus.PENDING,
                    reason="An unexpected error occurred; the lead will be retried.",
                    retry_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                )
                db.commit()
                result.failed += 1

    _complete_finished_campaigns(db)
    return result


def _complete_finished_campaigns(db: Session) -> None:
    """Mark a running campaign complete once no lead can be dialled again."""
    unfinished = (
        select(CampaignLead.campaign_id)
        .where(
            CampaignLead.status.in_(
                [LeadStatus.PENDING, LeadStatus.QUEUED, LeadStatus.DIALING]
            )
        )
        .distinct()
    )
    # Selected then updated, rather than one bulk UPDATE, because each
    # completion is an event the organisation asked to hear about.
    finished = db.execute(
        select(Campaign).where(
            Campaign.status == CampaignStatus.RUNNING, Campaign.id.notin_(unfinished)
        )
    ).scalars().all()
    now = datetime.now(timezone.utc)
    for campaign in finished:
        campaign.status = CampaignStatus.COMPLETED
        campaign.completed_at = now
        db.flush()
        events.emit(
            db, tenant_id=campaign.tenant_id, event=WebhookEvent.CAMPAIGN_COMPLETED,
            data=events.as_json(CampaignOut.model_validate(campaign)),
        )
    db.commit()

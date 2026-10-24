"""Call lifecycle.

One path places a call, and one path applies what a provider says about it.
The manual dialer, the campaign runner and the webhook handlers all go through
here, so billing, reputation and lead state can never be updated by one caller
and skipped by another.

Order matters and is deliberate:

* Credit is **authorised before** the provider is contacted, so a tenant
  without balance never incurs a carrier charge.
* The ``calls`` row is written **before** the dial, so a provider callback that
  arrives before the HTTP response has somewhere to land.
* Authorisation is **released** when the dial fails, so a failed attempt does
  not hold a tenant's credit.
"""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.phone import normalise_phone
from app.core.errors import ConflictError, NotFoundError, ProviderError, ValidationError
from app.models.calling import Call, Campaign, CampaignLead
from app.models.crm import Customer
from app.models.enums import (
    WebhookEvent,
    CallDirection,
    CallOutcome,
    CallStatus,
    LeadStatus,
    Provider,
)
from app.models.telephony import PhoneNumber
from app.providers.base import AgentSpec, CallSnapshot, OutboundCallRequest
from app.providers.outcomes import classify, describe
from app.providers.registry import get_voice_provider
from app.services import billing, events, reputation

logger = logging.getLogger(__name__)


def new_reference() -> str:
    """Our own handle for an attempt, echoed by providers that support it."""
    return secrets.token_urlsafe(12)


def callback_url(path: str) -> Optional[str]:
    """Absolute webhook URL, or None when this deployment has no public origin.

    Returning None rather than a localhost URL is deliberate: a provider that
    cannot reach the callback should not be given one, and the operator is told
    that transcripts will not arrive until PUBLIC_BASE_URL is set.
    """
    base = settings.public_base_url
    if not base.startswith("https://"):
        return None
    return f"{base}{path}"


# ------------------------------------------------------------------ placement
def create_call(
    db: Session,
    *,
    tenant_id: int,
    provider: Provider,
    to_number: str,
    from_number: Optional[PhoneNumber],
    customer: Optional[Customer] = None,
    campaign: Optional[Campaign] = None,
    lead: Optional[CampaignLead] = None,
    initiated_by_user_id: Optional[int] = None,
    direction: CallDirection = CallDirection.OUTBOUND,
    provider_call_id: Optional[str] = None,
) -> Call:
    """Record the attempt before anything external happens."""
    call = Call(
        tenant_id=tenant_id,
        provider=provider,
        direction=direction,
        provider_call_id=provider_call_id,
        campaign_id=campaign.id if campaign else None,
        lead_id=lead.id if lead else None,
        customer_id=customer.id if customer else None,
        initiated_by_user_id=initiated_by_user_id,
        from_number_id=from_number.id if from_number else None,
        from_number=from_number.phone_number if from_number else None,
        to_number=to_number,
        status=CallStatus.QUEUED,
        queued_at=datetime.now(timezone.utc),
    )
    db.add(call)
    db.flush()
    return call


def record_inbound(
    db: Session,
    *,
    number: PhoneNumber,
    caller: str,
    provider_call_id: str,
    engine: Optional[Provider] = None,
) -> Call:
    """Record a call someone made *to* us, at the moment it is answered.

    This is what lets the end-of-call report land: transcript, recording and
    outcome arrive keyed on the carrier's call id, and previously found no row
    to land on — inbound conversations happened and vanished.

    ``from_number_id`` is deliberately left null. It means "the caller ID we
    chose", which drives the reputation score; an inbound call says nothing
    about how the recipient's carrier treats our number. Billing, which keys
    on an outbound credit hold, likewise leaves an inbound call alone.
    Idempotent on the carrier's id, because carriers retry webhooks.
    """
    # The provider on the row is whoever reports on the call and can be asked
    # about it later: the carrier when it answers itself, or the voice engine
    # a bought-in number is bridged to (a Crazytel number answered by Vapi).
    provider = engine or number.provider
    existing = find_by_provider_call_id(
        db, provider=provider, provider_call_id=provider_call_id
    )
    if existing is not None:
        return existing

    from app.services import contacts as contact_service

    parsed = normalise_phone(caller)
    customer = (
        contact_service.find_or_create_by_phone(
            db, tenant_id=number.tenant_id, phone_e164=parsed.e164
        )
        if parsed.e164
        else None
    )
    call = create_call(
        db,
        tenant_id=number.tenant_id,
        provider=provider,
        to_number=number.phone_number,
        from_number=None,
        customer=customer,
        direction=CallDirection.INBOUND,
        provider_call_id=provider_call_id,
    )
    call.from_number = parsed.e164 or caller[:20]
    call.status = CallStatus.IN_PROGRESS
    call.started_at = call.answered_at = datetime.now(timezone.utc)
    db.flush()
    return call


async def place_call(
    db: Session,
    *,
    call: Call,
    agent: AgentSpec,
    billing_user_id: int,
    from_number_id_override: Optional[str] = None,
    caller_name: Optional[str] = None,
    max_duration_seconds: Optional[int] = None,
) -> Call:
    """Authorise credit, dial, and record the result.

    Raises :class:`PaymentRequiredError` before dialling when credit is short,
    and :class:`ProviderError` when the provider refuses. In both cases the
    call row is left in a terminal state that explains itself.
    """
    billing.authorise_call(db, call=call, user_id=billing_user_id)
    db.commit()

    provider = get_voice_provider(db, call.tenant_id, call.provider)
    reference = new_reference()

    request = OutboundCallRequest(
        to_number=call.to_number,
        from_number=call.from_number,
        agent=agent,
        reference=reference,
        caller_name=caller_name,
        status_callback_url=callback_url(f"/api/v1/webhooks/{call.provider.value}/status"),
        report_callback_url=callback_url(f"/api/v1/webhooks/{call.provider.value}/report"),
        from_number_id=from_number_id_override,
        max_duration_seconds=max_duration_seconds,
    )

    try:
        placed = await provider.place_call(request)
    except Exception as exc:
        # The provider never took the call, so the tenant must not be charged.
        call.status = CallStatus.FAILED
        call.outcome = CallOutcome.PROVIDER_ERROR
        call.provider_ended_reason = type(exc).__name__
        call.ended_at = datetime.now(timezone.utc)
        billing.release_authorisation(db, call=call, reason="provider refused the call")
        db.commit()
        logger.warning(
            "call_place_failed call_id=%s provider=%s", call.id, call.provider.value
        )
        raise

    call.provider_call_id = placed.provider_call_id
    call.status = placed.status
    call.started_at = datetime.now(timezone.utc)
    call.provider_payload = dict(placed.raw)

    try:
        db.commit()
    except IntegrityError:
        # The same provider call id already exists: a retry raced with us.
        db.rollback()
        raise ConflictError("That call has already been placed.")

    return call


# ------------------------------------------------------------------- updates
def apply_snapshot(db: Session, *, call: Call, snapshot: CallSnapshot) -> Call:
    """Fold a provider's view of a call into our record.

    Idempotent, and never regresses: providers deliver status updates out of
    order, so an "in progress" arriving after an "ended" must not reopen a
    completed call.
    """
    if call.status.is_terminal and not snapshot.status.is_terminal:
        logger.debug("snapshot_ignored call_id=%s reason=late_non_terminal", call.id)
        return call

    classification = classify(
        snapshot.ended_reason,
        provider=call.provider,
        status=snapshot.status.value,
        answered=snapshot.answered,
        duration_seconds=snapshot.duration_seconds,
    )

    call.status = classification.status if snapshot.status.is_terminal else snapshot.status
    if snapshot.ended_reason:
        call.provider_ended_reason = snapshot.ended_reason[:128]
    if call.status.is_terminal:
        call.outcome = classification.outcome

    call.started_at = call.started_at or snapshot.started_at
    call.answered_at = call.answered_at or snapshot.answered_at
    call.ended_at = call.ended_at or snapshot.ended_at
    if snapshot.duration_seconds is not None:
        call.duration_seconds = snapshot.duration_seconds
    elif call.started_at and call.ended_at and call.duration_seconds is None:
        call.duration_seconds = max(
            0, int((call.ended_at - call.started_at).total_seconds())
        )

    # Artifacts arrive progressively; never overwrite a value with an absence.
    if snapshot.answers and call.process_id is not None:
        from app.models.calling import CallProcess
        from app.services import processes as process_service

        process = db.get(CallProcess, call.process_id)
        if process is not None:
            call.answers = process_service.normalise_answers(process.capture_fields or [], snapshot.answers) or call.answers
    call.recording_url = snapshot.recording_url or call.recording_url
    call.transcript = snapshot.transcript or call.transcript
    call.summary = snapshot.summary or call.summary
    if snapshot.sentiment_score is not None:
        call.sentiment_score = snapshot.sentiment_score
    if snapshot.sentiment_label:
        call.sentiment_label = snapshot.sentiment_label[:32]

    merged = dict(call.provider_payload or {})
    merged.update(dict(snapshot.raw))
    call.provider_payload = merged

    db.flush()

    if call.status.is_terminal and call.billed_at is None:
        finalise(db, call=call)

    return call


def finalise(db: Session, *, call: Call) -> None:
    """Settle money, record reputation evidence, and advance the lead.

    Runs exactly once per call: ``billed_at`` is the guard, so a provider
    redelivering its end-of-call webhook cannot double-charge or double-count.
    """
    if call.billed_at is not None:
        return

    billing.settle_call(db, call=call)
    reputation.record_call_outcome(db, call=call)
    call.billed_at = datetime.now(timezone.utc)

    if call.lead_id is not None:
        _advance_lead(db, call=call)

    if call.customer_id is not None and call.outcome and call.outcome.is_connected:
        customer = db.get(Customer, call.customer_id)
        if customer is not None:
            customer.last_contacted_at = call.ended_at or datetime.now(timezone.utc)

    db.flush()
    events.emit(
        db,
        tenant_id=call.tenant_id,
        event=WebhookEvent.CALL_COMPLETED,
        data=call_event_data(call),
    )


def _advance_lead(db: Session, *, call: Call) -> None:
    """Decide whether this lead is finished or should be tried again.

    Retry policy comes from the campaign and from the outcome's own
    retryability, so a disconnected number is not dialled three more times
    while a busy signal is.
    """
    from datetime import timedelta

    lead = db.get(CampaignLead, call.lead_id)
    if lead is None:
        return

    lead.last_attempt_at = call.ended_at or datetime.now(timezone.utc)
    lead.last_outcome = call.outcome
    lead.claimed_at = None
    lead.claimed_by = None

    classification = classify(call.provider_ended_reason, duration_seconds=call.duration_seconds)
    campaign = db.get(Campaign, call.campaign_id) if call.campaign_id else None
    max_attempts = campaign.max_attempts if campaign else 1
    backoff = campaign.retry_backoff_minutes if campaign else 60

    if not classification.retryable:
        lead.status = LeadStatus.COMPLETED
        lead.next_attempt_at = None
        lead.status_reason = classification.label
        return

    if lead.attempt_count >= max_attempts:
        lead.status = LeadStatus.EXHAUSTED
        lead.next_attempt_at = None
        lead.status_reason = (
            f"No answer after {lead.attempt_count} attempts. {classification.label}"
        )
        return

    # Exponential backoff, so a number that is busy now is not hammered.
    delay_minutes = backoff * (2 ** max(0, lead.attempt_count - 1))
    lead.status = LeadStatus.PENDING
    lead.next_attempt_at = datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
    lead.status_reason = f"{classification.label} Retrying in {delay_minutes} minutes."


# ------------------------------------------------------------------- lookups
def call_event_data(call: Call) -> dict:
    """A call as a receiver sees it: the list shape plus the summary.

    The transcript is deliberately not included — it can be long, and an
    endpoint that wants it fetches the call by id.
    """
    from app.schemas.models import CallOut

    out = CallOut.model_validate(call)
    out.outcome_label = (
        describe(call.provider_ended_reason, duration_seconds=call.duration_seconds)
        if call.outcome
        else None
    )
    data = events.as_json(out)
    data["summary"] = call.summary
    return data


def find_by_provider_call_id(
    db: Session, *, provider: Provider, provider_call_id: str
) -> Optional[Call]:
    return db.execute(
        select(Call).where(
            Call.provider == provider, Call.provider_call_id == provider_call_id
        )
    ).scalar_one_or_none()


async def sync_call(db: Session, *, call: Call) -> Call:
    """Pull the provider's current view.

    Works for every provider, because it goes through the registry rather than
    assuming Vapi — the previous endpoint authenticated with the tenant's Vapi
    key unconditionally, so SignalWire calls could never be synced.
    """
    if not call.provider_call_id:
        raise ValidationError("This call has not been accepted by a provider yet.")

    snapshot = await fetch_provider_snapshot(db, call)
    apply_snapshot(db, call=call, snapshot=snapshot)
    db.commit()
    return call


async def fetch_provider_snapshot(db: Session, call: Call) -> CallSnapshot:
    """Ask whoever carries the call for its current state.

    A human call is carried by the conference engine, which is not a voice
    engine in the registry's sense; every other call belongs to one.
    """
    from app.models.enums import CallKind
    from app.services import human_calls

    if call.kind is CallKind.HUMAN:
        return await human_calls.fetch_snapshot(call)
    provider = get_voice_provider(db, call.tenant_id, call.provider)
    return await provider.fetch_call(call.provider_call_id)

"""Live call supervision and transfer.

FAB-04 in the audit. The previous implementation wrote a ``SupervisorSession``
row claiming a supervisor had listened to a call, then executed ``pass`` for
listen and whisper, and issued a bare ``<Say>`` against a call SID that did not
exist for barge and takeover. The dashboard above it displayed two invented
agents with invented sentiment scores.

Supervision only works if the agent and customer legs are in a **conference**;
there is no way to add a third party to a simple two-leg call. So:

* Agent calls are placed into a per-call conference.
* A supervisor joins that conference on a new leg, muted for listen, muted with
  ``coach`` pointed at the agent's leg for whisper, and unmuted for barge.
* Takeover drops the agent's leg and leaves the supervisor connected.

The session row reaches ``ACTIVE`` only after the carrier confirms the
supervisor leg was created. A failed attempt is recorded as ``FAILED`` with the
reason, so the audit trail can never assert monitoring that did not happen.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, NotFoundError, ProviderError, ValidationError
from app.models.calling import Call
from app.models.enums import (
    WebhookEvent,
    CallStatus,
    SupervisorMode,
    SupervisorSessionStatus,
    TransferStatus,
    TransferType,
)
from app.models.telephony import CallTransferLog, Queue, SupervisorSession
from app.models.tenancy import AuditLog, User
from app.providers.base import AgentHandoff
from app.services import events
from app.providers.markup import VoiceResponse, client_identity, e164, sip_uri
from app.providers.registry import get_twilio

logger = logging.getLogger(__name__)


def conference_name_for(call: Call) -> str:
    """Deterministic conference name for a call.

    Derived from our own call id rather than a provider SID, so it is stable,
    matches the markup validator's allowed character set, and does not leak a
    provider identifier into a name that appears in carrier logs.
    """
    return f"call-{call.tenant_id}-{call.id}"


def agent_identity(user: User) -> str:
    """Softphone client identity for an agent.

    Keyed on the user id, not the email address. The previous code used
    ``client:<email>``, which put user-controlled text into a dial target and
    broke whenever someone changed their address.
    """
    return client_identity(f"agent-{user.id}")


# ------------------------------------------------------------------ live view
def live_calls(db: Session, *, tenant_id: int, limit: int = 100) -> list[Call]:
    """Calls currently in progress for this tenant.

    This is the real source for the supervisor dashboard, which previously
    displayed a hardcoded array of two agents.
    """
    return list(
        db.execute(
            select(Call)
            .where(
                Call.tenant_id == tenant_id,
                Call.status.in_(
                    [CallStatus.QUEUED, CallStatus.RINGING, CallStatus.IN_PROGRESS]
                ),
            )
            .order_by(Call.started_at.desc().nulls_last())
            .limit(limit)
        )
        .scalars()
        .all()
    )


async def conference_participants(call: Call) -> list[dict]:
    """Who is on the call right now, read from the carrier."""
    try:
        return await get_twilio().list_conference_participants(conference_name_for(call))
    except ProviderError as exc:
        logger.info("conference_read_failed call_id=%s reason=%s", call.id, exc.message)
        return []


# ---------------------------------------------------------------- supervision
@dataclass(frozen=True)
class SupervisionResult:
    session: SupervisorSession
    conference: str
    supervisor_call_sid: Optional[str]


async def start_supervision(
    db: Session,
    *,
    call: Call,
    supervisor: User,
    mode: SupervisorMode,
) -> SupervisionResult:
    """Bring a supervisor onto a live call.

    Raises rather than recording a session when the call is not live or the
    carrier refuses; the trail records the failure either way.
    """
    if not call.status.is_terminal and call.status not in (
        CallStatus.RINGING,
        CallStatus.IN_PROGRESS,
    ):
        raise ConflictError("That call is not connected.")
    if call.status.is_terminal:
        raise ConflictError("That call has already ended.")
    if not call.provider_call_id:
        raise ConflictError("That call has no carrier reference yet.")

    conference = conference_name_for(call)
    session = SupervisorSession(
        tenant_id=call.tenant_id,
        supervisor_user_id=supervisor.id,
        agent_user_id=call.initiated_by_user_id,
        provider_call_sid=call.provider_call_id,
        conference_name=conference,
        mode=mode,
        status=SupervisorSessionStatus.REQUESTED,
    )
    db.add(session)
    db.flush()

    try:
        supervisor_call_sid = await _join_conference(
            call=call, supervisor=supervisor, mode=mode, conference=conference
        )
    except ProviderError as exc:
        session.status = SupervisorSessionStatus.FAILED
        session.failure_reason = exc.message[:255]
        session.ended_at = datetime.now(timezone.utc)
        db.flush()
        _audit(
            db,
            call=call,
            supervisor=supervisor,
            action=f"SUPERVISOR_{mode.value.upper()}_FAILED",
            detail={"reason": exc.message},
        )
        raise

    # Only now is it true that a supervisor is on the call.
    session.status = SupervisorSessionStatus.ACTIVE
    session.supervisor_call_sid = supervisor_call_sid
    db.flush()

    _audit(
        db,
        call=call,
        supervisor=supervisor,
        action=f"SUPERVISOR_{mode.value.upper()}",
        detail={"conference": conference, "supervisor_call_sid": supervisor_call_sid},
    )
    return SupervisionResult(
        session=session, conference=conference, supervisor_call_sid=supervisor_call_sid
    )


async def _join_conference(
    *, call: Call, supervisor: User, mode: SupervisorMode, conference: str
) -> Optional[str]:
    """Create the supervisor's leg with the right conference flags."""
    twilio = get_twilio()

    if mode is SupervisorMode.TAKEOVER:
        # Replace the agent: the supervisor joins unmuted and the agent's leg is
        # removed from the conference.
        response = VoiceResponse().dial_conference(
            conference, muted=False, start_on_enter=True
        )
        supervisor_sid = await twilio.create_call(
            to=f"client:{agent_identity(supervisor)}",
            from_=call.from_number or "",
            twiml=response.to_xml(),
        )
        await twilio.update_call(
            call.provider_call_id,
            twiml=VoiceResponse().say("You are being transferred to a supervisor.").hangup().to_xml(),
        )
        return supervisor_sid

    muted = mode in (SupervisorMode.LISTEN, SupervisorMode.WHISPER)
    coach = call.provider_call_id if mode is SupervisorMode.WHISPER else None

    response = VoiceResponse().dial_conference(
        conference,
        muted=muted,
        coaching_call_sid=coach,
        start_on_enter=False,
        end_on_exit=False,
    )
    return await twilio.create_call(
        to=f"client:{agent_identity(supervisor)}",
        from_=call.from_number or "",
        twiml=response.to_xml(),
    )


async def end_supervision(db: Session, *, session: SupervisorSession) -> None:
    if session.status is not SupervisorSessionStatus.ACTIVE:
        session.status = SupervisorSessionStatus.ENDED
        session.ended_at = datetime.now(timezone.utc)
        db.flush()
        return

    if session.supervisor_call_sid:
        try:
            await get_twilio().update_call(
                session.supervisor_call_sid, twiml=VoiceResponse().hangup().to_xml()
            )
        except ProviderError as exc:
            logger.info(
                "supervision_end_failed session_id=%s reason=%s", session.id, exc.message
            )

    session.status = SupervisorSessionStatus.ENDED
    session.ended_at = datetime.now(timezone.utc)
    db.flush()


async def set_hold(db: Session, *, call: Call, on_hold: bool) -> bool:
    """Put the customer leg on hold at the carrier.

    The softphone's hold button previously only changed the colour of an icon;
    the caller heard nothing change.
    """
    if not call.provider_call_id:
        raise ConflictError("That call has no carrier reference yet.")

    twilio = get_twilio()
    participants = await twilio.list_conference_participants(conference_name_for(call))
    target = next(
        (p for p in participants if p["call_sid"] == call.provider_call_id), None
    )
    if target is None:
        raise ConflictError(
            "That call is not in a conference, so it cannot be placed on hold."
        )

    return await twilio.update_participant(
        target["conference_sid"], target["call_sid"], hold=on_hold
    )


# -------------------------------------------------------------------- transfer
async def blind_transfer(
    db: Session,
    *,
    call: Call,
    actor: User,
    target_user: Optional[User] = None,
    target_phone: Optional[str] = None,
    target_sip_uri: Optional[str] = None,
    notes: Optional[str] = None,
) -> CallTransferLog:
    """Hand the call over and leave.

    The target is a colleague on the softphone, a phone number, or a SIP
    address — an extension or queue on the organisation's own PBX. The transfer
    record's status reflects what the carrier actually did; the previous
    implementation wrote "bridged" before attempting anything.
    """
    if not call.provider_call_id:
        raise ConflictError("That call has no carrier reference yet.")
    if target_user is None and not target_phone and not target_sip_uri:
        raise ValidationError("Choose an agent, a number or a SIP address to transfer to.")

    record = CallTransferLog(
        tenant_id=call.tenant_id,
        provider_call_sid=call.provider_call_id,
        from_user_id=actor.id,
        to_user_id=target_user.id if target_user else None,
        to_phone_e164=e164(target_phone, field="transfer destination") if target_phone else None,
        to_sip_uri=sip_uri(target_sip_uri, field="transfer destination") if target_sip_uri else None,
        transfer_type=TransferType.BLIND,
        status=TransferStatus.INITIATED,
        notes=notes,
    )
    db.add(record)
    db.flush()

    response = VoiceResponse()
    if target_user is not None:
        response.dial_client(agent_identity(target_user), caller_id=call.from_number)
    elif record.to_sip_uri:
        response.dial_sip(record.to_sip_uri, caller_id=call.from_number)
    else:
        response.dial_number(record.to_phone_e164, caller_id=call.from_number or "")

    try:
        await get_twilio().update_call(call.provider_call_id, twiml=response.to_xml())
    except ProviderError as exc:
        record.status = TransferStatus.FAILED
        record.failure_reason = exc.message[:255]
        db.flush()
        raise

    record.status = TransferStatus.BRIDGED
    record.completed_at = datetime.now(timezone.utc)
    db.flush()
    _emit_handoff(db, call=call, record=record)
    return record


def _emit_handoff(db: Session, *, call: Call, record: CallTransferLog) -> None:
    events.emit(
        db,
        tenant_id=call.tenant_id,
        event=WebhookEvent.CALL_HANDED_OFF,
        data={
            "call_id": call.id,
            "contact_id": call.customer_id,
            "campaign_id": call.campaign_id,
            "transfer_id": record.id,
            "transfer_type": record.transfer_type.value,
            "target": record.to_sip_uri or record.to_phone_e164
            or (f"user:{record.to_user_id}" if record.to_user_id else None),
            "by_agent": record.from_user_id is None,
            "at": (record.completed_at or datetime.now(timezone.utc)).isoformat(),
        },
    )


async def start_warm_transfer(
    db: Session,
    *,
    call: Call,
    actor: User,
    target_user: Optional[User] = None,
    target_sip_uri: Optional[str] = None,
    notes: Optional[str] = None,
) -> CallTransferLog:
    """Put the customer on hold and open a consultation leg to the target.

    The target is a colleague on the softphone or a SIP address on the PBX;
    either way the consultation leg is a new call that lands with the actor.
    """
    if not call.provider_call_id:
        raise ConflictError("That call has no carrier reference yet.")
    if target_user is None and not target_sip_uri:
        raise ValidationError("A warm transfer needs a colleague or a SIP address to consult.")

    conference = conference_name_for(call)
    record = CallTransferLog(
        tenant_id=call.tenant_id,
        provider_call_sid=call.provider_call_id,
        from_user_id=actor.id,
        to_user_id=target_user.id if target_user else None,
        to_sip_uri=sip_uri(target_sip_uri, field="transfer destination") if target_sip_uri else None,
        transfer_type=TransferType.WARM,
        status=TransferStatus.INITIATED,
        conference_name=conference,
        notes=notes,
    )
    db.add(record)
    db.flush()

    twilio = get_twilio()
    try:
        await set_hold(db, call=call, on_hold=True)
        await twilio.create_call(
            to=f"client:{agent_identity(target_user)}" if target_user else record.to_sip_uri,
            from_=call.from_number or "",
            twiml=VoiceResponse()
            .say("Connecting you to a colleague for a handover.")
            .dial_client(agent_identity(actor))
            .to_xml(),
        )
    except (ProviderError, ConflictError) as exc:
        record.status = TransferStatus.FAILED
        record.failure_reason = getattr(exc, "message", str(exc))[:255]
        db.flush()
        raise

    record.status = TransferStatus.CONSULTING
    db.flush()
    return record


async def complete_warm_transfer(
    db: Session, *, record: CallTransferLog, call: Call, bridge: bool
) -> CallTransferLog:
    """Finish a consultation: connect the customer, or return to the agent."""
    if record.status is not TransferStatus.CONSULTING:
        raise ConflictError("That transfer is no longer in consultation.")

    twilio = get_twilio()
    try:
        if bridge:
            response = VoiceResponse()
            if record.to_sip_uri:
                response.dial_sip(record.to_sip_uri, caller_id=call.from_number)
            else:
                target = db.get(User, record.to_user_id) if record.to_user_id else None
                if target is None:
                    raise ValidationError("The agent being transferred to no longer exists.")
                response.dial_client(agent_identity(target), caller_id=call.from_number)
            await twilio.update_call(record.provider_call_sid, twiml=response.to_xml())
            record.status = TransferStatus.BRIDGED
            record.completed_at = datetime.now(timezone.utc)
            _emit_handoff(db, call=call, record=record)
        else:
            await set_hold(db, call=call, on_hold=False)
            record.status = TransferStatus.CANCELLED
    except ProviderError as exc:
        record.status = TransferStatus.FAILED
        record.failure_reason = exc.message[:255]
        db.flush()
        raise

    record.completed_at = datetime.now(timezone.utc)
    db.flush()
    return record


def record_agent_handoff(db: Session, *, call: Call, handoff: AgentHandoff) -> Optional[CallTransferLog]:
    """Record that the AI agent handed a call to a person.

    ``from_user_id`` is null: nobody on this platform made the decision. Kept
    idempotent on (call, target) because engines redeliver webhooks, and two
    rows for one hand-off would double-count it in every report.
    """
    existing = db.execute(
        select(CallTransferLog).where(
            CallTransferLog.provider_call_sid == call.provider_call_id,
            CallTransferLog.from_user_id.is_(None),
        )
    ).scalars().first()
    if existing is not None:
        return existing

    is_sip = handoff.target.lower().startswith(("sip:", "sips:"))
    record = CallTransferLog(
        tenant_id=call.tenant_id,
        provider_call_sid=call.provider_call_id,
        from_user_id=None,
        to_sip_uri=handoff.target if is_sip else None,
        to_phone_e164=None if is_sip else handoff.target[:20],
        transfer_type=TransferType.WARM if handoff.warm else TransferType.BLIND,
        status=TransferStatus.BRIDGED,
        notes=handoff.label,
        completed_at=datetime.now(timezone.utc),
    )
    db.add(record)
    db.flush()
    logger.info(
        "agent_handoff call_id=%s target=%s warm=%s", call.id, handoff.target, handoff.warm
    )
    _emit_handoff(db, call=call, record=record)
    return record


def _audit(
    db: Session, *, call: Call, supervisor: User, action: str, detail: dict
) -> None:
    db.add(
        AuditLog(
            tenant_id=call.tenant_id,
            actor_user_id=supervisor.id,
            action=action,
            entity_type="call",
            entity_id=str(call.id),
            detail=detail,
        )
    )

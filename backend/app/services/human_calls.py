"""Human calls: a person on each end, the platform in the middle.

What management asked for is what every contact-centre product calls
click-to-call: a staff member presses *Call* on a contact, their own device
rings — mobile, desk phone, or the browser softphone — they hear "connecting
you to Priya Nair, press 1", and the customer is then rung from the business
number. The same shape in reverse answers an inbound call on a number that is
set to ring a person.

Both legs sit in a per-call conference, which is what makes hold, transfer,
listen, whisper and barge work on a human call exactly as they do on an AI
call — the supervision service is built on that conference. The customer's
leg is the call's provider reference, so every status webhook, transfer and
hold that keys on ``provider_call_id`` acts on the right party.

Money and evidence: credit is held before the agent's device rings and
settled on the customer leg's real outcome. A call the agent never picked up
is cancelled and refunded, and it says nothing about the caller ID or the
contact, so it is not counted against either.

Twilio is the only engine with conference control in this platform, so it
carries every human leg; the number the customer sees is therefore a Twilio
number. That is stated in ``CARRIER`` rather than assumed in several places.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import (
    ConflictError,
    ProviderError,
    ProviderNotConfiguredError,
    ValidationError,
)
from app.core.phone import format_for_speech, normalise_phone
from app.models.calling import Call
from app.models.crm import Customer
from app.models.enums import (
    CallDirection,
    CallKind,
    CallStatus,
    NumberStatus,
    Provider,
    UserDevice,
)
from app.models.telephony import PhoneNumber
from app.models.tenancy import Tenant, User
from app.providers.base import CallSnapshot
from app.providers.markup import VoiceResponse, sip_uri as validate_sip_uri
from app.providers.registry import get_twilio
from app.services import billing, calls as call_service, dialer
from app.services.calls import callback_url
from app.services.supervision import agent_identity, conference_name_for

logger = logging.getLogger(__name__)

#: The engine that carries human legs. Conference control — hold, transfer,
#: supervision — exists only on Twilio in this platform.
CARRIER = Provider.TWILIO

#: Twilio call statuses that mean the leg is over, and how each is reported.
_TERMINAL_STATUSES = {"completed", "busy", "no-answer", "failed", "canceled"}

#: What an agent leg ending *before* the customer was reached means.
_AGENT_LEG_REASONS = {
    "no-answer": "agent-no-answer",
    "busy": "agent-busy",
    "failed": "agent-failed",
    "canceled": "agent-failed",
    # Picked up and hung up without pressing 1: voicemail, or a change of mind.
    "completed": "agent-declined",
}


# ------------------------------------------------------------------ devices
@dataclass(frozen=True)
class DeviceTarget:
    """Where the carrier dials to reach a person, and whether to ask first."""

    device: UserDevice
    #: ``client:agent-7``, an E.164 number, or a SIP address.
    address: str
    #: A phone or desk phone is answered by whoever — or whatever — picks up,
    #: so the person is asked to press a key before the customer is bridged.
    #: The browser softphone answers only when the person clicks *Accept*.
    whisper: bool


def device_target(user: User, device: Optional[UserDevice] = None) -> DeviceTarget:
    """Where to ring the user: the device they chose for this call, or their
    default. Refuses with what to set when that device is incomplete."""
    chosen = device or user.device
    if chosen is UserDevice.PHONE:
        if not user.phone_e164:
            raise ValidationError(
                "Add your phone number under Settings › My device before calling from your phone."
            )
        return DeviceTarget(UserDevice.PHONE, user.phone_e164, whisper=True)
    if chosen is UserDevice.SIP:
        if not user.sip_uri:
            raise ValidationError(
                "Add your desk phone's SIP address under Settings › My device first."
            )
        return DeviceTarget(UserDevice.SIP, user.sip_uri, whisper=True)
    return DeviceTarget(UserDevice.BROWSER, f"client:{agent_identity(user)}", whisper=False)


def set_device(
    user: User, *, device: UserDevice, phone: Optional[str], sip: Optional[str], region: Optional[str]
) -> User:
    """Store how a person is reached, validated the way a dialled number would be."""
    phone_e164: Optional[str] = None
    if phone and phone.strip():
        parsed = normalise_phone(phone, region)
        if not parsed.is_valid or not parsed.e164:
            raise ValidationError(parsed.error or "That is not a valid phone number.")
        phone_e164 = parsed.e164
    sip_address = validate_sip_uri(sip, field="SIP address") if sip and sip.strip() else None

    if device is UserDevice.PHONE and not phone_e164:
        raise ValidationError("Enter the phone number to ring before choosing it as your device.")
    if device is UserDevice.SIP and not sip_address:
        raise ValidationError("Enter the desk phone's SIP address before choosing it as your device.")

    user.device = device
    user.phone_e164 = phone_e164
    user.sip_uri = sip_address
    return user


# ---------------------------------------------------------------- caller ID
def caller_id_for(
    db: Session, *, agent: User, destination: str, number_id: Optional[int] = None
) -> PhoneNumber:
    """The number the customer sees.

    An explicit choice must be one the agent may use: theirs, or a shared
    number; never a colleague's. Otherwise the same evidence-ranked choice
    campaigns make, with the agent's own numbers first.
    """
    if number_id is not None:
        number = db.get(PhoneNumber, number_id)
        if (
            number is None
            or number.tenant_id != agent.tenant_id
            or number.status is not NumberStatus.ACTIVE
            or number.provider is not CARRIER
        ):
            raise ValidationError("That caller ID is not available for a call you make yourself.")
        if number.assigned_to_user_id not in (None, agent.id):
            raise ValidationError("That number belongs to a colleague.")
        return number

    chosen = dialer.select_caller_id(
        db,
        tenant_id=agent.tenant_id,
        provider=CARRIER,
        destination=destination,
        for_user_id=agent.id,
    )
    if chosen is None:
        raise ConflictError(
            "No number is available to call from. Ask an administrator to assign you a "
            f"{CARRIER.value.title()} number under Phone numbers."
        )
    return chosen


# ----------------------------------------------------------------- outbound
async def start_outbound(
    db: Session,
    *,
    agent: User,
    destination: str,
    customer: Optional[Customer],
    caller_id: PhoneNumber,
    display_name: Optional[str] = None,
    device: Optional[UserDevice] = None,
) -> Call:
    """Ring the agent's device; the customer is dialled once they accept.

    The row and the credit hold exist before the carrier is asked for
    anything, so a refused or unanswered agent leg is a cancelled call with
    its money returned, never a charge with no record.
    """
    target = device_target(agent, device)
    _require_public_origin()
    if target.device is UserDevice.PHONE and destination == agent.phone_e164:
        raise ValidationError(
            "That is your own phone. Enter the customer's number; your phone is rung first "
            "automatically, then theirs."
        )

    call = call_service.create_call(
        db,
        tenant_id=agent.tenant_id,
        provider=CARRIER,
        to_number=destination,
        from_number=caller_id,
        customer=customer,
        initiated_by_user_id=agent.id,
    )
    call.kind = CallKind.HUMAN
    db.flush()
    billing.authorise_call(db, call=call, user_id=agent.id)
    db.commit()

    whom = display_name or format_for_speech(destination)
    try:
        agent_leg_sid = await get_twilio().create_call(
            to=target.address,
            from_=caller_id.phone_number,
            twiml=_agent_leg_markup(call, target, whom=whom).to_xml(),
            status_callback=_human_url(call, "agent-status"),
            timeout=settings.human_call_ring_timeout_seconds,
        )
    except ProviderError:
        _end_before_customer(db, call, reason="agent-failed")
        db.commit()
        raise

    call.provider_payload = {
        **(call.provider_payload or {}),
        "agent_leg_sid": agent_leg_sid,
        "device": target.device.value,
    }
    call.status = CallStatus.RINGING
    call.started_at = datetime.now(timezone.utc)
    db.commit()
    logger.info(
        "human_call_started call_id=%s tenant_id=%s device=%s", call.id, call.tenant_id, target.device.value
    )
    return call


# ------------------------------------------------------------------ inbound
async def start_inbound_to_person(
    db: Session, *, call: Call, agent: User, caller: str
) -> VoiceResponse:
    """Answer an inbound call by ringing the assigned person's device.

    Returns the markup for the *caller's* leg: it waits in the call's
    conference while the agent's device rings. If the agent does not accept,
    the agent-leg status webhook replaces that wait with a spoken message.
    """
    target = device_target(agent)
    _require_public_origin()
    call.kind = CallKind.HUMAN
    db.flush()

    agent_leg_sid = await get_twilio().create_call(
        to=target.address,
        # The carrier only lets us present a number we own; the caller's own
        # number is spoken in the whisper instead.
        from_=call.to_number,
        twiml=_agent_leg_markup(call, target, whom=format_for_speech(caller)).to_xml(),
        status_callback=_human_url(call, "agent-status"),
        timeout=settings.human_call_ring_timeout_seconds,
    )
    call.provider_payload = {
        **(call.provider_payload or {}),
        "agent_leg_sid": agent_leg_sid,
        "device": target.device.value,
    }
    db.flush()

    return VoiceResponse().dial_conference(
        conference_name_for(call),
        start_on_enter=False,
        end_on_exit=True,
        record=True,
        recording_status_callback=_human_url(call, "recording"),
    )


# ------------------------------------------------------------------- accept
async def accept(db: Session, *, call: Call, digits: str) -> VoiceResponse:
    """The agent's device answered: bridge, or record the refusal.

    For an outbound call this is the moment the customer is dialled. For an
    inbound one the customer is already waiting in the conference.
    """
    if call.status.is_terminal:
        return VoiceResponse().say("This call has already ended.").hangup()

    payload = dict(call.provider_payload or {})
    asked_for_key = payload.get("device") in (UserDevice.PHONE.value, UserDevice.SIP.value)
    if asked_for_key and (digits or "").strip() != "1":
        if call.direction is CallDirection.OUTBOUND:
            _end_before_customer(db, call, reason="agent-declined")
        else:
            await _tell_caller_nobody_answered(db, call, reason="agent-declined")
        return VoiceResponse().say("Call declined.").hangup()

    conference = conference_name_for(call)
    if call.direction is CallDirection.OUTBOUND and not call.provider_call_id:
        customer_leg = VoiceResponse().dial_conference(
            conference, start_on_enter=False, end_on_exit=True, wait_url=""
        )
        customer_sid = await get_twilio().create_call(
            to=call.to_number,
            from_=call.from_number or "",
            twiml=customer_leg.to_xml(),
            status_callback=callback_url("/api/v1/webhooks/voice/status"),
        )
        call.provider_call_id = customer_sid

    payload["agent_accepted_at"] = datetime.now(timezone.utc).isoformat()
    call.provider_payload = payload
    db.flush()

    # The agent starts the conference and ends it on leaving; recording covers
    # the whole bridge from this moment.
    return VoiceResponse().dial_conference(
        conference,
        start_on_enter=True,
        end_on_exit=True,
        record=call.direction is CallDirection.OUTBOUND,
        recording_status_callback=(
            _human_url(call, "recording") if call.direction is CallDirection.OUTBOUND else None
        ),
        wait_url="",
    )


# ------------------------------------------------------------- agent status
async def agent_leg_ended(db: Session, *, call: Call, status: str) -> None:
    """The agent's leg is over. Only matters if the customer was never bridged."""
    status_text = (status or "").lower()
    if status_text not in _TERMINAL_STATUSES:
        return
    payload = call.provider_payload or {}
    if payload.get("agent_accepted_at") or call.status.is_terminal:
        # Bridged (or already settled): the customer leg tells the rest.
        return
    reason = _AGENT_LEG_REASONS.get(status_text, "agent-failed")
    if call.direction is CallDirection.OUTBOUND:
        _end_before_customer(db, call, reason=reason)
    else:
        await _tell_caller_nobody_answered(db, call, reason=reason)


# ---------------------------------------------------------------- recording
def record_recording(db: Session, *, call: Call, recording_url: str) -> None:
    """The carrier's mixed recording of the bridge, fetched through the proxy."""
    if recording_url:
        call.recording_url = recording_url
        db.flush()


# ------------------------------------------------------------------ hang up
async def hang_up(db: Session, *, call: Call) -> bool:
    """End a human call from the platform: both legs, whichever exist."""
    if call.status.is_terminal:
        return False
    twilio = get_twilio()
    payload = call.provider_payload or {}
    ended_any = False
    for sid in (call.provider_call_id, payload.get("agent_leg_sid")):
        if not sid:
            continue
        try:
            await twilio.update_call(sid, twiml=VoiceResponse().hangup().to_xml())
            ended_any = True
        except ProviderError as exc:
            logger.info("human_call_hangup_leg_failed call_id=%s reason=%s", call.id, exc.message)
    if not call.provider_call_id:
        # The customer was never dialled: settle it now rather than waiting
        # for a callback about a leg we just hung up.
        _end_before_customer(db, call, reason="agent-declined")
    return ended_any


# ---------------------------------------------------------- device testing
async def ring_device_test(db: Session, *, user: User) -> str:
    """Ring the person's device with a spoken confirmation. Returns what was rung."""
    target = device_target(user)
    if target.device is UserDevice.BROWSER:
        raise ValidationError(
            "The browser softphone is tested from the Dialer: it shows Ready when it is registered."
        )
    _require_public_origin()
    caller_id = dialer.select_caller_id(
        db,
        tenant_id=user.tenant_id,
        provider=CARRIER,
        destination=user.phone_e164 or "",
        for_user_id=user.id,
    )
    if caller_id is None:
        raise ConflictError(
            f"No {CARRIER.value.title()} number is available to ring you from. Ask an "
            "administrator to assign one under Phone numbers."
        )
    tenant = db.get(Tenant, user.tenant_id)
    organisation = tenant.name if tenant else "your organisation"
    await get_twilio().create_call(
        to=target.address,
        from_=caller_id.phone_number,
        twiml=VoiceResponse()
        .say(f"This is a test call from {organisation}. Your device is set up to take calls.")
        .hangup()
        .to_xml(),
        timeout=settings.human_call_ring_timeout_seconds,
    )
    return target.address


# ------------------------------------------------------------ carrier view
def snapshot_from_twilio(
    *,
    call_sid: str,
    status: str,
    duration: Any = None,
    started_at: Optional[datetime] = None,
    ended_at: Optional[datetime] = None,
    ended_reason: Optional[str] = None,
    raw: Optional[Mapping[str, Any]] = None,
) -> CallSnapshot:
    """One mapping from Twilio's call status to the platform's, used by both
    the status webhook and polling, so the two can never disagree."""
    status_text = (status or "").lower()
    if status_text in _TERMINAL_STATUSES:
        mapped = CallStatus.COMPLETED
    elif status_text == "in-progress":
        mapped = CallStatus.IN_PROGRESS
    elif status_text == "ringing":
        mapped = CallStatus.RINGING
    else:
        mapped = CallStatus.QUEUED
    seconds = int(duration) if duration is not None and str(duration).isdigit() else None
    return CallSnapshot(
        provider_call_id=call_sid,
        status=mapped,
        ended_reason=(ended_reason or status_text or None) if mapped.is_terminal else None,
        answered=True if status_text in ("in-progress", "completed") else None,
        answered_at=datetime.now(timezone.utc) if status_text == "in-progress" else None,
        started_at=started_at,
        ended_at=ended_at,
        duration_seconds=seconds,
        raw=dict(raw or {}),
    )


async def fetch_snapshot(call: Call) -> CallSnapshot:
    """The carrier's current view of the customer leg, for polling and sync."""
    if not call.provider_call_id:
        raise ValidationError("This call has not reached the customer yet.")
    fetched = await get_twilio().fetch_call(call.provider_call_id)
    return snapshot_from_twilio(
        call_sid=call.provider_call_id,
        status=str(fetched.get("status") or ""),
        duration=fetched.get("duration"),
        started_at=fetched.get("start_time"),
        ended_at=fetched.get("end_time"),
        ended_reason=agent_outcome(call),
        raw=fetched,
    )


def agent_outcome(call: Call) -> Optional[str]:
    """The agent-side reason recorded on an inbound call nobody picked up, so
    the customer leg's ordinary "completed" is not read as a conversation."""
    return (call.provider_payload or {}).get("agent_outcome")


# ------------------------------------------------------------------ helpers
def _agent_leg_markup(call: Call, target: DeviceTarget, *, whom: str) -> VoiceResponse:
    accept_url = _human_url(call, "accept")
    response = VoiceResponse()
    if target.whisper:
        response.gather_digit(
            f"Connecting you to {whom}. Press 1 to accept.", action_url=accept_url, timeout=10
        )
        response.say("No answer. Goodbye.").hangup()
    else:
        response.say(f"Connecting you to {whom}.").redirect(accept_url)
    return response


def _human_url(call: Call, leaf: str) -> str:
    url = callback_url(f"/api/v1/webhooks/voice/human/{call.id}/{leaf}")
    if url is None:  # pragma: no cover - guarded by _require_public_origin
        raise ProviderNotConfiguredError(_NO_ORIGIN_MESSAGE, provider=CARRIER.value)
    return url


_NO_ORIGIN_MESSAGE = (
    "Calls you make yourself need the server's public HTTPS address, because the "
    "carrier asks it what to do when your device answers. An administrator must set "
    "PUBLIC_BASE_URL."
)


def _require_public_origin() -> None:
    if callback_url("/") is None:
        raise ProviderNotConfiguredError(_NO_ORIGIN_MESSAGE, provider=CARRIER.value)


def _end_before_customer(db: Session, call: Call, *, reason: str) -> None:
    """Settle a call whose customer was never dialled: cancelled, refunded."""
    call.provider_payload = {**(call.provider_payload or {}), "agent_outcome": reason}
    call_service.apply_snapshot(
        db,
        call=call,
        snapshot=CallSnapshot(
            provider_call_id=call.provider_call_id or "",
            status=CallStatus.CANCELLED,
            ended_reason=reason,
            ended_at=datetime.now(timezone.utc),
        ),
    )
    logger.info("human_call_not_bridged call_id=%s reason=%s", call.id, reason)


async def _tell_caller_nobody_answered(db: Session, call: Call, *, reason: str) -> None:
    """An inbound caller is waiting in the conference: say so, and end it."""
    call.provider_payload = {**(call.provider_payload or {}), "agent_outcome": reason}
    db.flush()
    if call.provider_call_id:
        try:
            await get_twilio().update_call(
                call.provider_call_id,
                twiml=VoiceResponse()
                .say("Sorry, nobody is available to take your call right now. Please try again later.")
                .hangup()
                .to_xml(),
            )
        except ProviderError as exc:
            logger.info("human_call_fallback_failed call_id=%s reason=%s", call.id, exc.message)
    logger.info("inbound_human_call_unanswered call_id=%s reason=%s", call.id, reason)

"""Provider callbacks.

Every endpoint here is publicly reachable, so every endpoint verifies a
signature before it does anything. The previous ``/api/twilio/voice`` verified
nothing and interpolated the request body straight into TwiML.

Handlers are deliberately forgiving about *content* and strict about
*authenticity*: a payload shape we do not recognise returns 200 so the provider
stops retrying, while an unsigned or wrongly signed request is refused.
"""
from __future__ import annotations

import logging
from typing import Annotated, Any, Mapping, Optional

from fastapi import APIRouter, Depends, Form, Header, Request, Response
from sqlalchemy.orm import Session

from app.core.errors import AppError, AuthenticationError
from app.db.session import get_db
from app.models.calling import Call
from app.models.enums import CallKind, NumberInboundPolicy, Provider
from app.models.telephony import PhoneNumber
from app.models.tenancy import TenantSettings
from app.providers import webhook_auth
from app.providers.markup import VoiceResponse, swml_ai_agent, swml_message
from app.providers.signalwire import SignalWireProvider
from app.providers.vapi import VapiProvider
from app.core.config import settings
from app.core.security import decrypt_secret
from app.providers.base import ProviderCredentials
from app.core.phone import normalise_phone
from app.services import (
    calls as call_service,
    dialer,
    human_calls,
    processes as process_service,
    supervision as supervision_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

DbSession = Annotated[Session, Depends(get_db)]

#: Returned to a provider when the payload was authentic but not actionable.
ACKNOWLEDGED = {"received": True}


def _canonical_url(request: Request) -> str:
    return webhook_auth.canonical_url(
        str(request.url), forwarded_proto=request.headers.get("x-forwarded-proto")
    )


# ============================================================ outbound status
@router.post("/vapi/status")
@router.post("/vapi/report")
async def vapi_callback(
    request: Request,
    db: DbSession,
    x_vapi_secret: Annotated[Optional[str], Header()] = None,
) -> dict:
    """Vapi status updates and end-of-call reports.

    Vapi sends a configured header rather than signing the body, so the shared
    secret is compared in constant time. The secret is per tenant, resolved
    from the call the payload refers to.
    """
    body = await request.body()
    payload = await _json(request)

    provider = VapiProvider(ProviderCredentials(api_key="unused-for-parsing"))

    # The agent handing a call to a person arrives as its own message type,
    # carrying the destination the end-of-call report will not.
    handoff = provider.parse_transfer(payload)
    if handoff is not None:
        call = call_service.find_by_provider_call_id(
            db, provider=Provider.VAPI, provider_call_id=handoff.provider_call_id
        )
        if call is None:
            return ACKNOWLEDGED
        secret = _tenant_vapi_secret(db, call.tenant_id)
        webhook_auth.verify_vapi(signature=x_vapi_secret, body=body, secret=secret)
        supervision_service.record_agent_handoff(db, call=call, handoff=handoff)
        db.commit()
        return ACKNOWLEDGED

    snapshot = provider.parse_webhook(payload)
    if snapshot is None or not snapshot.provider_call_id:
        return ACKNOWLEDGED

    call = call_service.find_by_provider_call_id(
        db, provider=Provider.VAPI, provider_call_id=snapshot.provider_call_id
    )
    if call is None:
        # A call *to* a number this platform connected to Vapi has no row yet:
        # Vapi answered it directly. The number identifies the organisation,
        # whose secret the request is then checked against.
        number = _vapi_inbound_number(db, snapshot.raw)
        if number is None:
            logger.info("webhook_unknown_call provider=vapi")
            return ACKNOWLEDGED
        secret = _tenant_vapi_secret(db, number.tenant_id)
        webhook_auth.verify_vapi(signature=x_vapi_secret, body=body, secret=secret)
        customer = snapshot.raw.get("customer") if isinstance(snapshot.raw.get("customer"), dict) else {}
        call = call_service.record_inbound(
            db,
            number=number,
            caller=str(customer.get("number") or ""),
            provider_call_id=snapshot.provider_call_id,
            engine=Provider.VAPI,
        )
        process = process_service.resolve(db, number.tenant_id, process_id=number.process_id)
        call.process_id = process.id if process is not None else None
        logger.info(
            "inbound_call_recorded provider=vapi tenant_id=%s number=%s call_id=%s",
            number.tenant_id, number.phone_number, call.id,
        )
    else:
        secret = _tenant_vapi_secret(db, call.tenant_id)
        webhook_auth.verify_vapi(signature=x_vapi_secret, body=body, secret=secret)

    call_service.apply_snapshot(db, call=call, snapshot=snapshot)
    db.commit()
    return ACKNOWLEDGED


def _vapi_inbound_number(db: Session, raw: Mapping[str, Any]) -> Optional[PhoneNumber]:
    """The platform number an inbound Vapi call arrived on, if it is one of ours."""
    if raw.get("type") != "inboundPhoneCall" or not raw.get("phoneNumberId"):
        return None
    return (
        db.query(PhoneNumber)
        .filter(PhoneNumber.voice_engine_number_id == str(raw["phoneNumberId"]))
        .one_or_none()
    )


@router.post("/signalwire/status")
@router.post("/signalwire/report")
async def signalwire_callback(
    request: Request,
    db: DbSession,
    x_signalwire_signature: Annotated[Optional[str], Header()] = None,
) -> dict:
    """SignalWire Calling-API callbacks, signed over the raw body."""
    body = await request.body()
    webhook_auth.verify_signalwire_json(signature=x_signalwire_signature, body=body)

    payload = await _json(request)
    provider = SignalWireProvider(_signalwire_credentials())
    snapshot = provider.parse_webhook(payload)
    if snapshot is None or not snapshot.provider_call_id:
        return ACKNOWLEDGED

    call = call_service.find_by_provider_call_id(
        db, provider=Provider.SIGNALWIRE, provider_call_id=snapshot.provider_call_id
    )
    if call is None:
        return ACKNOWLEDGED

    call_service.apply_snapshot(db, call=call, snapshot=snapshot)
    db.commit()
    return ACKNOWLEDGED


# ============================================================ inbound voice
@router.post("/signalwire/inbound")
async def signalwire_inbound(
    request: Request,
    db: DbSession,
    x_signalwire_signature: Annotated[Optional[str], Header()] = None,
) -> Response:
    """Answer an inbound call on a SignalWire number.

    A number handled by an SWML script URL is asked for its document with a
    JSON body (``{"call": {"call_id", "from", "to", ...}}``) signed over the raw
    body — the same shape and signature as every other SWML callback, and not
    the compatibility API's form post the previous single endpoint expected.

    The call is recorded here, at the moment it is answered. That is what lets
    the end-of-call report land: it arrives keyed on this ``call_id``, and it
    previously found no row and was dropped.
    """
    body = await request.body()
    webhook_auth.verify_signalwire_json(signature=x_signalwire_signature, body=body)
    payload = await _json(request)

    call_info = payload.get("call") if isinstance(payload.get("call"), dict) else {}
    call_id = str(call_info.get("call_id") or "").strip()
    called = str(call_info.get("to_number") or call_info.get("to") or "").strip()
    caller = str(call_info.get("from_number") or call_info.get("from") or "").strip()

    number = _number_for(db, called)
    if number is None or not call_id:
        logger.info("inbound_call_unknown_number provider=signalwire")
        return _json_response(swml_message("This number is not in service."))

    policy = number.inbound_policy
    if policy is NumberInboundPolicy.NONE:
        return _json_response(swml_message("This number is not in service."))

    if policy is NumberInboundPolicy.PERSON:
        # A SignalWire number that should reach a person: the person's device
        # is on Twilio's softphone, which SignalWire cannot ring directly. The
        # honest answer until a SIP device is set is to say so, not to guess.
        return _json_response(
            swml_message("This number is not set up to reach a person yet.")
        )

    agent = dialer.resolve_tenant_agent(db, number.tenant_id, process_id=number.process_id)
    if not agent.prompt:
        return _json_response(
            swml_message("This number is not configured to take calls yet.")
        )

    call = call_service.record_inbound(db, number=number, caller=caller, provider_call_id=call_id)
    call.process_id = agent.process_id
    db.commit()

    # The caller is matched to a contact on the way in, so the script can use
    # what is known about them, exactly as on an outbound call.
    variables = process_service.call_variables(call.customer)
    if caller:
        variables["caller_number"] = caller
    prompt, first_message, variables = process_service.hide_phone_from_speech(
        agent.prompt, agent.first_message, variables
    )
    return _json_response(
        swml_ai_agent(
            prompt,
            answer_first=True,
            post_prompt_url=call_service.callback_url("/api/v1/webhooks/signalwire/report"),
            context=variables or None,
            voice=agent.voice,
            handoff=agent.handoff,
            first_message=first_message,
            capture=agent.capture,
        )
    )


@router.post("/voice/inbound")
async def inbound_voice(
    request: Request,
    db: DbSession,
    x_twilio_signature: Annotated[Optional[str], Header()] = None,
) -> Response:
    """Answer an inbound call on a Twilio number.

    Twilio cannot run the agent, so a Twilio number's policy is a person or
    nothing; the AI policy is refused for it when set. The call is still
    recorded, so a person's inbound calls appear in history like the AI's.
    """
    form = dict(await request.form())
    webhook_auth.verify_twilio(
        url=_canonical_url(request), form_params=form, signature=x_twilio_signature
    )

    called = str(form.get("To") or form.get("Called") or "").strip()
    caller = str(form.get("From") or form.get("Caller") or "").strip()
    call_sid = str(form.get("CallSid") or "").strip()

    number = _number_for(db, called)
    if number is None:
        logger.info("inbound_call_unknown_number provider=twilio")
        return _twiml(VoiceResponse().say("This number is not in service.").hangup())

    if number.inbound_policy is not NumberInboundPolicy.PERSON:
        return _twiml(
            VoiceResponse().say("This number is not set up to take calls.").hangup()
        )

    from app.models.tenancy import User

    agent = db.get(User, number.assigned_to_user_id) if number.assigned_to_user_id else None
    if agent is None or not agent.is_active:
        return _twiml(
            VoiceResponse().say("No agent is available to take this call.").hangup()
        )

    if not call_sid:
        return _twiml(VoiceResponse().say("This call could not be connected.").hangup())

    call = call_service.record_inbound(db, number=number, caller=caller, provider_call_id=call_sid)
    try:
        response = await human_calls.start_inbound_to_person(db, call=call, agent=agent, caller=caller)
    except AppError as exc:
        # The person's device is not set up, or the carrier refused to ring
        # it. The caller hears that, not silence; the call stays recorded.
        logger.warning(
            "inbound_person_unreachable number=%s user_id=%s reason=%s", number.phone_number, agent.id, exc
        )
        db.commit()
        return _twiml(
            VoiceResponse()
            .say("Sorry, nobody is available to take your call right now. Please try again later.")
            .hangup()
        )
    db.commit()
    return _twiml(response)


def _number_for(db: Session, called: str) -> Optional[PhoneNumber]:
    if not called:
        return None
    parsed = normalise_phone(called)
    candidate = parsed.e164 or called
    return db.query(PhoneNumber).filter(PhoneNumber.phone_number == candidate).one_or_none()


@router.post("/voice/status")
async def voice_status(
    request: Request,
    db: DbSession,
    x_twilio_signature: Annotated[Optional[str], Header()] = None,
) -> dict:
    """Twilio call-progress events for softphone calls."""
    form = dict(await request.form())
    webhook_auth.verify_twilio(
        url=_canonical_url(request), form_params=form, signature=x_twilio_signature
    )

    call_sid = str(form.get("CallSid") or "").strip()
    if not call_sid:
        return ACKNOWLEDGED

    call = call_service.find_by_provider_call_id(
        db, provider=Provider.TWILIO, provider_call_id=call_sid
    )
    if call is None:
        return ACKNOWLEDGED

    call_service.apply_snapshot(
        db,
        call=call,
        snapshot=human_calls.snapshot_from_twilio(
            call_sid=call_sid,
            status=str(form.get("CallStatus") or ""),
            duration=form.get("CallDuration"),
            ended_reason=human_calls.agent_outcome(call),
            raw=form,
        ),
    )
    db.commit()
    return ACKNOWLEDGED


# ============================================================ human calls
async def _human_call(request: Request, db: Session, call_id: int, signature: Optional[str]) -> tuple[Call, dict]:
    """A Twilio-signed request about one of our human calls."""
    form = dict(await request.form())
    webhook_auth.verify_twilio(url=_canonical_url(request), form_params=form, signature=signature)
    call = db.get(Call, call_id)
    if call is None or call.kind is not CallKind.HUMAN or call.provider is not Provider.TWILIO:
        raise AuthenticationError("This request could not be verified.")
    return call, form


@router.post("/voice/human/{call_id}/accept")
async def human_call_accept(
    call_id: int,
    request: Request,
    db: DbSession,
    x_twilio_signature: Annotated[Optional[str], Header()] = None,
) -> Response:
    """The staff member's device answered: bridge, or record the refusal."""
    call, form = await _human_call(request, db, call_id, x_twilio_signature)
    response = await human_calls.accept(db, call=call, digits=str(form.get("Digits") or ""))
    db.commit()
    return _twiml(response)


@router.post("/voice/human/{call_id}/agent-status")
async def human_call_agent_status(
    call_id: int,
    request: Request,
    db: DbSession,
    x_twilio_signature: Annotated[Optional[str], Header()] = None,
) -> dict:
    """Progress of the staff member's own leg."""
    call, form = await _human_call(request, db, call_id, x_twilio_signature)
    await human_calls.agent_leg_ended(db, call=call, status=str(form.get("CallStatus") or ""))
    db.commit()
    return ACKNOWLEDGED


@router.post("/voice/human/{call_id}/recording")
async def human_call_recording(
    call_id: int,
    request: Request,
    db: DbSession,
    x_twilio_signature: Annotated[Optional[str], Header()] = None,
) -> dict:
    """The carrier finished the bridge's recording."""
    call, form = await _human_call(request, db, call_id, x_twilio_signature)
    if str(form.get("RecordingStatus") or "completed").lower() == "completed":
        human_calls.record_recording(db, call=call, recording_url=str(form.get("RecordingUrl") or ""))
        db.commit()
    return ACKNOWLEDGED


# ================================================================== chatwoot
@router.post("/chatwoot/{tenant_id}")
async def chatwoot_webhook(
    tenant_id: int,
    request: Request,
    db: DbSession,
    x_chatwoot_signature: Annotated[Optional[str], Header()] = None,
    x_chatwoot_timestamp: Annotated[Optional[str], Header()] = None,
) -> dict:
    """Inbound Chatwoot events.

    The tenant is named in the path and the signature is verified against
    *that* tenant's secret, so one organisation cannot write contacts into
    another's account. The previous handler wrote contacts with no tenant at all.

    Only contact events are acted on. Conversations and messages are read from
    Chatwoot when the inbox is open, so a missed delivery loses nothing.
    """
    body = await request.body()

    row = (
        db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant_id).one_or_none()
    )
    if row is None:
        raise AuthenticationError("This request could not be verified.")

    webhook_auth.verify_chatwoot(
        signature=x_chatwoot_signature,
        timestamp=x_chatwoot_timestamp,
        body=body,
        secret=decrypt_secret(row.chatwoot_webhook_secret),
    )

    payload = await _json(request)
    if payload.get("event") in ("contact_created", "contact_updated"):
        from app.services.chatwoot import upsert_contact_from_webhook

        # Chatwoot merges the contact's own fields into the payload beside
        # ``event``; there is no ``contact`` wrapper.
        upsert_contact_from_webhook(db, tenant_id=tenant_id, contact=payload)
        db.commit()

    return ACKNOWLEDGED


# =================================================================== helpers
async def _json(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _twiml(response: VoiceResponse) -> Response:
    return Response(content=response.to_xml(), media_type="application/xml")


def _json_response(document: dict) -> Response:
    import json

    return Response(content=json.dumps(document), media_type="application/json")


def _tenant_vapi_secret(db: Session, tenant_id: int) -> str:
    """What Vapi presents on callbacks for this organisation.

    The platform-generated secret handed to Vapi when a number was connected;
    failing that, the organisation's own webhook secret, for an organisation
    that configured Vapi's server URL by hand before numbers were connected
    here.
    """
    row = (
        db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant_id).one_or_none()
    )
    if row is None:
        return ""
    return decrypt_secret(row.vapi_server_secret) or decrypt_secret(row.webhook_secret)


def _signalwire_credentials() -> ProviderCredentials:
    return ProviderCredentials(
        api_key=settings.signalwire_api_token.get_secret_value(),
        project_id=settings.signalwire_project_id,
        space_url=settings.signalwire_space_url,
    )

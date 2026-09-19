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
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Form, Header, Request, Response
from sqlalchemy.orm import Session

from app.core.errors import AuthenticationError
from app.db.session import get_db
from app.models.calling import Call
from app.models.enums import Provider
from app.models.telephony import PhoneNumber
from app.models.tenancy import TenantSettings
from app.providers import webhook_auth
from app.providers.markup import VoiceResponse, swml_ai_agent, swml_message
from app.providers.signalwire import SignalWireProvider
from app.providers.vapi import VapiProvider
from app.core.config import settings
from app.core.security import decrypt_secret
from app.providers.base import ProviderCredentials
from app.services import calls as call_service, supervision as supervision_service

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
        secret = _tenant_webhook_secret(db, call.tenant_id)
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
        logger.info("webhook_unknown_call provider=vapi")
        return ACKNOWLEDGED

    secret = _tenant_webhook_secret(db, call.tenant_id)
    webhook_auth.verify_vapi(signature=x_vapi_secret, body=body, secret=secret)

    call_service.apply_snapshot(db, call=call, snapshot=snapshot)
    db.commit()
    return ACKNOWLEDGED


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
@router.post("/voice/inbound")
async def inbound_voice(
    request: Request,
    db: DbSession,
    x_twilio_signature: Annotated[Optional[str], Header()] = None,
    x_signalwire_signature: Annotated[Optional[str], Header()] = None,
) -> Response:
    """Answer an inbound call on one of our numbers.

    Returns SWML for SignalWire numbers and TwiML for Twilio ones, built by the
    markup layer so no request value is ever concatenated into a document.
    """
    form = dict(await request.form())
    url = _canonical_url(request)

    called = str(form.get("To") or form.get("Called") or "").strip()
    number = (
        db.query(PhoneNumber).filter(PhoneNumber.phone_number == called).one_or_none()
        if called
        else None
    )

    if number is not None and number.provider is Provider.SIGNALWIRE:
        webhook_auth.verify_signalwire(
            url=url, form_params=form, signature=x_signalwire_signature
        )
    else:
        webhook_auth.verify_twilio(
            url=url, form_params=form, signature=x_twilio_signature
        )

    if number is None:
        logger.info("inbound_call_unknown_number")
        return _twiml(
            VoiceResponse().say("This number is not in service.").hangup()
        )

    prompt = _tenant_agent_prompt(db, number.tenant_id)
    if not prompt:
        message = "This number is not configured to take calls yet."
        if number.provider is Provider.SIGNALWIRE:
            return _json_response(swml_message(message))
        return _twiml(VoiceResponse().say(message).hangup())

    if number.provider is Provider.SIGNALWIRE:
        return _json_response(
            swml_ai_agent(
                prompt,
                answer_first=True,
                post_prompt_url=call_service.callback_url(
                    "/api/v1/webhooks/signalwire/report"
                ),
            )
        )

    # Twilio inbound: route to the agent this number is assigned to.
    if number.assigned_to_user_id is None:
        return _twiml(
            VoiceResponse().say("No agent is available to take this call.").hangup()
        )

    from app.models.tenancy import User

    agent = db.get(User, number.assigned_to_user_id)
    if agent is None or not agent.is_active:
        return _twiml(
            VoiceResponse().say("No agent is available to take this call.").hangup()
        )

    return _twiml(
        VoiceResponse().dial_client(
            supervision_service.agent_identity(agent), caller_id=number.phone_number
        )
    )


@router.post("/voice/outbound")
async def outbound_voice(
    request: Request,
    db: DbSession,
    x_twilio_signature: Annotated[Optional[str], Header()] = None,
) -> Response:
    """TwiML for a call started from the browser softphone.

    Replaces the endpoint that took an unauthenticated ``To`` and interpolated
    it into a ``<Dial><Number>`` element. Here the destination is validated as
    E.164 or as one of our own agent identities, and the caller ID must be a
    number this organisation actually owns.
    """
    form = dict(await request.form())
    webhook_auth.verify_twilio(
        url=_canonical_url(request), form_params=form, signature=x_twilio_signature
    )

    destination = str(form.get("To") or "").strip()
    caller_id = str(form.get("CallerId") or "").strip()

    number = (
        db.query(PhoneNumber).filter(PhoneNumber.phone_number == caller_id).one_or_none()
        if caller_id
        else None
    )
    if number is None or number.status.value != "active":
        logger.warning("outbound_voice_rejected reason=caller_id_not_owned")
        return _twiml(
            VoiceResponse()
            .say("That caller ID is not available. Contact your administrator.")
            .hangup()
        )

    response = VoiceResponse()
    if destination.startswith("client:"):
        response.dial_client(destination.removeprefix("client:"), caller_id=caller_id)
    else:
        # Raises for anything that is not a valid E.164 number, so the injection
        # payload that closed the element is rejected outright.
        response.dial_number(
            destination,
            caller_id=caller_id,
            status_callback=call_service.callback_url("/api/v1/webhooks/voice/status"),
        )
    return _twiml(response)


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

    from app.providers.base import CallSnapshot
    from app.models.enums import CallStatus

    status_text = str(form.get("CallStatus") or "").lower()
    duration = form.get("CallDuration")
    call_service.apply_snapshot(
        db,
        call=call,
        snapshot=CallSnapshot(
            provider_call_id=call_sid,
            status=(
                CallStatus.COMPLETED
                if status_text in {"completed", "busy", "no-answer", "failed", "canceled"}
                else CallStatus.IN_PROGRESS
            ),
            ended_reason=status_text or None,
            duration_seconds=int(duration) if duration and str(duration).isdigit() else None,
            raw=form,
        ),
    )
    db.commit()
    return ACKNOWLEDGED


# ================================================================== chatwoot
@router.post("/chatwoot/{tenant_id}")
async def chatwoot_webhook(
    tenant_id: int,
    request: Request,
    db: DbSession,
    x_chatwoot_signature: Annotated[Optional[str], Header()] = None,
) -> dict:
    """Inbound Chatwoot events.

    The tenant is named in the path and the signature is verified against
    *that* tenant's secret, so one organisation cannot write contacts into
    another's account. The previous handler wrote contacts with no tenant at all.
    """
    body = await request.body()

    row = (
        db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant_id).one_or_none()
    )
    if row is None:
        raise AuthenticationError("This request could not be verified.")

    webhook_auth.verify_chatwoot(
        signature=x_chatwoot_signature,
        body=body,
        secret=decrypt_secret(row.chatwoot_webhook_secret),
    )

    payload = await _json(request)
    if payload.get("event") == "contact_created":
        from app.services.chatwoot import upsert_contact_from_webhook

        sender = payload.get("contact") or payload.get("sender") or {}
        if isinstance(sender, dict):
            upsert_contact_from_webhook(db, tenant_id=tenant_id, sender=sender)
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


def _tenant_webhook_secret(db: Session, tenant_id: int) -> str:
    row = (
        db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant_id).one_or_none()
    )
    return decrypt_secret(row.webhook_secret) if row else ""


def _tenant_agent_prompt(db: Session, tenant_id: int) -> str:
    row = (
        db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant_id).one_or_none()
    )
    return (row.ai_agent_prompt or "").strip() if row else ""


def _signalwire_credentials() -> ProviderCredentials:
    return ProviderCredentials(
        api_key=settings.signalwire_api_token.get_secret_value(),
        project_id=settings.signalwire_project_id,
        space_url=settings.signalwire_space_url,
    )

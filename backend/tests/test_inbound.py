"""Inbound calls.

Inbound is an AI conversation in this product. What was wrong: SignalWire
numbers were answered by the agent but nothing recorded the call, so the
end-of-call report — transcript, summary, outcome — arrived, found no row and
was dropped. The inbound agent was also built from the prompt alone, without
the organisation's voice or hand-off destinations, and the endpoint parsed a
form and checked a compatibility-API signature for a webhook that SignalWire
sends as signed JSON.

What these tests hold: a signed inbound request produces a recorded call, a
contact, and an SWML document carrying the organisation's agent in full; the
report then lands on that row; policy is honoured; and an inbound call never
touches billing or the caller-ID reputation score.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.errors import ValidationError
from app.models import (
    Call,
    CallDirection,
    CallOutcome,
    Customer,
    NumberInboundPolicy,
    NumberStatus,
    PhoneNumber,
    Provider,
    Role,
    TenantSettings,
    Transaction,
)
from app.services import numbers as number_service

SIGNING_KEY = "PSK_test_inbound"
TWILIO_TOKEN = "twilio-test-token"


# ---------------------------------------------------------------- helpers
def _signed_json(payload: dict) -> tuple[bytes, dict]:
    body = json.dumps(payload).encode()
    digest = hmac.new(SIGNING_KEY.encode(), body, hashlib.sha256).hexdigest()
    return body, {"x-signalwire-signature": f"sha256={digest}", "content-type": "application/json"}


def _twilio_signature(url: str, form: dict) -> str:
    payload = url + "".join(f"{key}{form[key]}" for key in sorted(form))
    return base64.b64encode(
        hmac.new(TWILIO_TOKEN.encode(), payload.encode(), hashlib.sha1).digest()
    ).decode()


def _inbound_payload(call_id="sw-call-1", to="+61345178340", frm="+61406511984") -> dict:
    return {
        "call": {
            "call_id": call_id,
            "direction": "inbound",
            "type": "phone",
            "from": frm,
            "to": to,
            "from_number": frm,
            "to_number": to,
        },
        "vars": {},
        "params": {},
    }


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setattr(settings, "signalwire_signing_key", SecretStr(SIGNING_KEY))
    monkeypatch.setattr(settings, "twilio_auth_token", SecretStr(TWILIO_TOKEN))
    # The report needs somewhere to be sent. Without a public origin the
    # document carries no report URL at all — see the test on that below.
    monkeypatch.setattr(settings, "public_base_url", "https://api.example.com")


@pytest.fixture
def org(api, keys):
    """An organisation with an agent, a voice, a hand-off and one number."""
    from app.core.security import encrypt_secret, hash_password
    from app.models import Tenant, TenantStatus, User

    db = api.db
    tenant = Tenant(name="Inbound Co", slug="inbound-co", status=TenantStatus.ACTIVE)
    db.add(tenant)
    db.flush()
    owner = User(
        tenant_id=tenant.id, email="owner@inbound.example",
        password_hash=hash_password("Thunder-Valley-42"),
        full_name="Owner", role=Role.ADMIN, is_active=True,
    )
    db.add(owner)
    db.add(
        TenantSettings(
            tenant_id=tenant.id,
            ai_agent_prompt="You are the receptionist for Inbound Co.",
            voice_settings={"voice_id": "Rachel", "language": "en-AU"},
            handoff_settings={
                "destinations": [
                    {
                        "label": "Sales team",
                        "target": "sip:sales@pbx.example.com",
                        "description": "The caller asks about pricing.",
                    }
                ]
            },
            webhook_secret=encrypt_secret("unused"),
        )
    )
    number = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.SIGNALWIRE, phone_number="+61345178340",
        country="AU", status=NumberStatus.ACTIVE,
    )
    db.add(number)
    db.flush()
    twilio_number = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.TWILIO, phone_number="+61345178341",
        country="AU", status=NumberStatus.ACTIVE, assigned_to_user_id=owner.id,
        assignment_type="agent", inbound_policy=NumberInboundPolicy.PERSON,
    )
    db.add(twilio_number)
    db.commit()
    return {"tenant": tenant, "owner": owner, "number": number, "twilio_number": twilio_number, "db": db}


# ===================================================== the AI answers, recorded
def test_an_inbound_call_is_answered_by_the_full_agent_and_recorded(api, org):
    body, headers = _signed_json(_inbound_payload())
    response = api.client.post("/api/v1/webhooks/signalwire/inbound", content=body, headers=headers)
    assert response.status_code == 200, response.text

    document = response.json()
    ai = next(step["ai"] for step in document["sections"]["main"] if "ai" in step)
    # The organisation's agent, not a prompt-only stand-in.
    assert "receptionist" in ai["prompt"]["text"]
    assert ai["languages"][0]["voice"] == "elevenlabs.Rachel"
    assert ai["SWAIG"]["functions"][0]["function"] == "hand_off_to_sales_team"
    assert ai["post_prompt_url"].endswith("/api/v1/webhooks/signalwire/report")

    db = org["db"]
    db.expire_all()
    call = db.query(Call).filter(Call.provider_call_id == "sw-call-1").one()
    assert call.direction is CallDirection.INBOUND
    assert call.to_number == "+61345178340"
    assert call.from_number == "+61406511984"
    assert call.from_number_id is None, "an inbound call says nothing about our caller ID"
    contact = db.get(Customer, call.customer_id)
    assert contact.phone_e164 == "+61406511984"
    assert contact.source == "inbound"


def test_without_a_public_origin_the_report_has_nowhere_to_go(api, org, monkeypatch):
    """Honest rather than hopeful: a localhost report URL would be handed to
    the carrier and fail silently. The call is still recorded; the transcript
    will not arrive until PUBLIC_BASE_URL is set, and the operator check says
    so."""
    monkeypatch.setattr(settings, "public_base_url", "")
    body, headers = _signed_json(_inbound_payload())
    response = api.client.post("/api/v1/webhooks/signalwire/inbound", content=body, headers=headers)

    ai = next(step["ai"] for step in response.json()["sections"]["main"] if "ai" in step)
    assert "post_prompt_url" not in ai
    assert org["db"].query(Call).filter(Call.provider_call_id == "sw-call-1").count() == 1


def test_a_repeated_inbound_request_records_one_call(api, org):
    body, headers = _signed_json(_inbound_payload())
    for _ in range(2):
        api.client.post("/api/v1/webhooks/signalwire/inbound", content=body, headers=headers)
    assert org["db"].query(Call).filter(Call.provider_call_id == "sw-call-1").count() == 1


def test_a_known_caller_is_matched_not_duplicated(api, org):
    db = org["db"]
    db.add(
        Customer(
            tenant_id=org["tenant"].id, external_id="CRM-1", first_name="Marcus", last_name="Vance",
            phone_raw="+61406511984", phone_e164="+61406511984",
        )
    )
    db.commit()

    body, headers = _signed_json(_inbound_payload())
    api.client.post("/api/v1/webhooks/signalwire/inbound", content=body, headers=headers)

    db.expire_all()
    call = db.query(Call).filter(Call.provider_call_id == "sw-call-1").one()
    assert db.get(Customer, call.customer_id).external_id == "CRM-1"
    assert db.query(Customer).filter(Customer.phone_e164 == "+61406511984").count() == 1


def test_the_report_lands_on_the_recorded_call(api, org):
    """The whole point: transcript, summary and outcome now have a row."""
    body, headers = _signed_json(_inbound_payload())
    api.client.post("/api/v1/webhooks/signalwire/inbound", content=body, headers=headers)

    report, report_headers = _signed_json(
        {
            "action": "post_conversation",
            "call_id": "sw-call-1",
            "caller_id_number": "+61406511984",
            "call_start_date": 1758300000000000,
            "call_answer_date": 1758300001000000,
            "call_end_date": 1758300091000000,
            "call_log": [
                {"role": "system", "content": "..."},
                {"role": "assistant", "content": "Inbound Co, how can I help?"},
                {"role": "user", "content": "What do you charge?"},
            ],
            "post_prompt_data": {"raw": "Caller asked about pricing.", "substituted": "Caller asked about pricing."},
        }
    )
    response = api.client.post("/api/v1/webhooks/signalwire/report", content=report, headers=report_headers)
    assert response.status_code == 200

    db = org["db"]
    db.expire_all()
    call = db.query(Call).filter(Call.provider_call_id == "sw-call-1").one()
    assert call.outcome is CallOutcome.ANSWERED_HUMAN
    assert call.duration_seconds == 90
    assert "Caller: What do you charge?" in call.transcript
    assert call.summary == "Caller asked about pricing."
    # Nothing was charged: there was no hold to settle, and the reputation
    # engine has no caller ID to score.
    assert db.query(Transaction).count() == 0


# ================================================================== policy
def test_a_number_out_of_service_answers_so_and_records_nothing(api, org):
    db = org["db"]
    org["number"].inbound_policy = NumberInboundPolicy.NONE
    db.commit()

    body, headers = _signed_json(_inbound_payload())
    response = api.client.post("/api/v1/webhooks/signalwire/inbound", content=body, headers=headers)

    assert "not in service" in json.dumps(response.json())
    assert db.query(Call).count() == 0


def test_an_unknown_number_is_refused_politely(api, org):
    body, headers = _signed_json(_inbound_payload(to="+61399999999"))
    response = api.client.post("/api/v1/webhooks/signalwire/inbound", content=body, headers=headers)
    assert response.status_code == 200
    assert "not in service" in json.dumps(response.json())


def test_an_unsigned_inbound_request_is_refused(api, org):
    response = api.client.post("/api/v1/webhooks/signalwire/inbound", json=_inbound_payload())
    assert response.status_code == 401


def test_the_ai_policy_needs_something_to_run_the_agent(db, tenant_factory):
    tenant = tenant_factory()
    twilio = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.TWILIO, phone_number="+61345178342",
        country="AU", status=NumberStatus.ACTIVE,
    )
    db.add(twilio)
    db.flush()

    with pytest.raises(ValidationError, match="cannot run the AI agent"):
        number_service.set_inbound_policy(db, number=twilio, policy=NumberInboundPolicy.AI)

    # Bridged to a voice engine, the same carrier's number can.
    twilio.voice_engine_number_id = "vapi-number-1"
    number_service.set_inbound_policy(db, number=twilio, policy=NumberInboundPolicy.AI)
    assert twilio.inbound_policy is NumberInboundPolicy.AI


def test_the_person_policy_needs_a_person(db, tenant_factory):
    tenant = tenant_factory()
    number = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.SIGNALWIRE, phone_number="+61345178343",
        country="AU", status=NumberStatus.ACTIVE,
    )
    db.add(number)
    db.flush()
    with pytest.raises(ValidationError, match="Assign this number to a person"):
        number_service.set_inbound_policy(db, number=number, policy=NumberInboundPolicy.PERSON)


# ============================================================ Twilio, a person
def test_a_twilio_number_for_a_person_rings_them_and_is_recorded(api, org, monkeypatch):
    """The person's device — here the browser softphone — is rung as its own
    leg into the call's conference; the caller waits there. What used to be
    a bare ``<Dial><Client>`` with no row and no recording."""
    from types import SimpleNamespace

    from app.services import human_calls

    legs = []

    async def create_call(*, to, from_, twiml, status_callback=None, timeout=None):
        legs.append(SimpleNamespace(to=to, from_=from_, twiml=twiml))
        return "CA-agent-leg"

    monkeypatch.setattr(human_calls, "get_twilio", lambda: SimpleNamespace(create_call=create_call))

    form = {"To": "+61345178341", "From": "+61406511984", "CallSid": "CA-inbound-1"}
    # Twilio signs the public URL. Behind a TLS proxy the app sees http://, so
    # verification reconstructs the URL from PUBLIC_BASE_URL — the test signs
    # what a real Twilio would sign, not what the test client happens to send.
    url = f"{settings.public_base_url}/api/v1/webhooks/voice/inbound"
    response = api.client.post(
        "/api/v1/webhooks/voice/inbound",
        data=form,
        headers={"X-Twilio-Signature": _twilio_signature(url, form)},
    )
    assert response.status_code == 200, response.text
    assert "<Conference" in response.text and 'record="record-from-start"' in response.text
    assert legs and legs[0].to == f"client:agent-{org['owner'].id}"

    db = org["db"]
    db.expire_all()
    call = db.query(Call).filter(Call.provider_call_id == "CA-inbound-1").one()
    assert call.direction is CallDirection.INBOUND
    assert call.provider is Provider.TWILIO
    assert call.provider_payload["agent_leg_sid"] == "CA-agent-leg"


# ============================================================ history
def test_call_history_can_be_filtered_by_direction(api, org):
    body, headers = _signed_json(_inbound_payload())
    api.client.post("/api/v1/webhooks/signalwire/inbound", content=body, headers=headers)

    session = api.client.post(
        "/api/v1/auth/login",
        json={"email": "owner@inbound.example", "password": "Thunder-Valley-42"},
    ).json()
    auth = {"Authorization": f"Bearer {session['access_token']}"}

    inbound = api.client.get("/api/v1/calls", params={"direction": "inbound"}, headers=auth).json()
    outbound = api.client.get("/api/v1/calls", params={"direction": "outbound"}, headers=auth).json()

    assert inbound["total"] == 1
    assert inbound["items"][0]["direction"] == "inbound"
    assert inbound["items"][0]["from_number"] == "+61406511984"
    assert outbound["total"] == 0


# ================================================ a Crazytel number on Vapi
def test_an_inbound_call_answered_by_vapi_on_a_connected_number_is_recorded(api, org):
    """Found live: Vapi answered a call to a connected Crazytel number and this
    platform never recorded it, because the webhook only knew calls it had
    placed. An inbound call is matched to the number by Vapi's number id,
    checked against that organisation's secret, and recorded with its
    transcript."""
    from app.core.security import encrypt_secret

    db = org["db"]
    tenant = org["tenant"]
    row = db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant.id).one()
    row.vapi_server_secret = encrypt_secret("vapi-cb-secret")
    db.add(
        PhoneNumber(
            tenant_id=tenant.id, provider=Provider.CRAZYTEL, phone_number="+61370369710",
            country="AU", status=NumberStatus.ACTIVE, voice_engine_number_id="vapi-num-9",
        )
    )
    db.commit()

    report = {
        "message": {
            "type": "end-of-call-report",
            "endedReason": "customer-ended-call",
            "call": {
                "id": "vapi-call-1", "type": "inboundPhoneCall", "phoneNumberId": "vapi-num-9",
                "customer": {"number": "+61406511984"}, "status": "ended",
                "startedAt": "2026-09-23T13:40:00.000Z", "endedAt": "2026-09-23T13:41:30.000Z",
            },
            "artifact": {"transcript": "AI: Aussie Green Marks, how can I help?\nUser: Just testing."},
        }
    }

    rejected = api.client.post(
        "/api/v1/webhooks/vapi/report", json=report, headers={"x-vapi-secret": "wrong"}
    )
    assert rejected.status_code == 401
    assert db.query(Call).count() == 0

    accepted = api.client.post(
        "/api/v1/webhooks/vapi/report", json=report, headers={"x-vapi-secret": "vapi-cb-secret"}
    )
    assert accepted.status_code == 200, accepted.text

    db.expire_all()
    call = db.query(Call).one()
    assert call.direction is CallDirection.INBOUND
    assert call.provider is Provider.VAPI
    assert call.tenant_id == tenant.id
    assert call.to_number == "+61370369710"
    assert call.from_number == "+61406511984"
    assert "Just testing" in (call.transcript or "")
    assert call.customer_id is not None
    caller = db.get(Customer, call.customer_id)
    assert caller.phone_e164 == "+61406511984"

    # Vapi retries: the same report lands on the same row.
    api.client.post("/api/v1/webhooks/vapi/report", json=report, headers={"x-vapi-secret": "vapi-cb-secret"})
    assert db.query(Call).count() == 1

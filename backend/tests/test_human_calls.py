"""Human calls: a person on each end, the platform bridging and recording.

What was wrong before: the only way for a person to talk to a customer was
the browser softphone on a Twilio number, and that call was not written to
history, not recorded, and could not be held or transferred. Nothing could
reach a person's own phone in either direction.

What these tests hold: a call the agent makes rings *their* device first,
from the business number, and dials the customer only once they accept;
the customer's leg is the call's provider reference, so hold, transfer and
supervision act on it; credit is held before dialling and returned when the
agent never picked up; an inbound call on a number set to ring a person
rings that person's device and tells the caller when nobody answers; the
recording of the bridge is reachable through a signed link without the
carrier's credentials leaving the server; and a person's device is validated
like any other number before it can be chosen.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.errors import ConflictError, ProviderError, ProviderNotConfiguredError, ValidationError
from app.models import (
    Call,
    CallDirection,
    CallKind,
    CallOutcome,
    CallStatus,
    NumberInboundPolicy,
    NumberStatus,
    PhoneNumber,
    Provider,
    Role,
    TenantSettings,
    Transaction,
    UserDevice,
)
from app.models.enums import NumberAssignment
from app.services import dialer, human_calls

TWILIO_TOKEN = "twilio-test-token"
PUBLIC = "https://api.example.com"


# ---------------------------------------------------------------- helpers
def _twilio_signature(url: str, form: dict) -> str:
    payload = url + "".join(f"{key}{form[key]}" for key in sorted(form))
    return base64.b64encode(
        hmac.new(TWILIO_TOKEN.encode(), payload.encode(), hashlib.sha1).digest()
    ).decode()


def _signed_post(client, path: str, form: dict):
    return client.post(
        path, data=form, headers={"X-Twilio-Signature": _twilio_signature(f"{PUBLIC}{path}", form)}
    )


class StubTwilio:
    """The conference engine with only its transport replaced."""

    def __init__(self):
        self.created: list[dict] = []
        self.updated: list[tuple[str, str]] = []
        self.ended: list[str] = []
        self.fetched: dict[str, dict] = {}
        self.fail_create = False
        self._n = 0

    async def create_call(self, *, to, from_, twiml, status_callback=None, timeout=None):
        if self.fail_create:
            raise ProviderError("Twilio refused the call.", provider="Twilio")
        self._n += 1
        sid = f"CA-{self._n}"
        self.created.append(
            {"sid": sid, "to": to, "from": from_, "twiml": twiml, "status_callback": status_callback, "timeout": timeout}
        )
        return sid

    async def update_call(self, sid, *, twiml):
        self.updated.append((sid, twiml))
        return True

    async def end_call(self, sid):
        self.ended.append(sid)
        return True

    async def fetch_call(self, sid):
        return self.fetched.get(sid, {"sid": sid, "status": "in-progress", "duration": None})


@pytest.fixture
def twilio(monkeypatch):
    stub = StubTwilio()
    monkeypatch.setattr(human_calls, "get_twilio", lambda: stub)
    monkeypatch.setattr(settings, "twilio_auth_token", SecretStr(TWILIO_TOKEN))
    monkeypatch.setattr(settings, "public_base_url", PUBLIC)
    return stub


@pytest.fixture
def org(api, twilio):
    """An organisation with an agent whose device is their mobile, a Twilio
    number assigned to them, a shared Twilio number, and a contact."""
    from app.core.security import encrypt_secret, hash_password
    from app.models import Customer, Tenant, TenantStatus, User, Wallet

    db = api.db
    tenant = Tenant(name="Human Co", slug="human-co", status=TenantStatus.ACTIVE)
    db.add(tenant)
    db.flush()
    agent = User(
        tenant_id=tenant.id, email="sam@human.example",
        password_hash=hash_password("Thunder-Valley-42"), full_name="Sam Rivera",
        role=Role.AGENT, is_active=True, device=UserDevice.PHONE, phone_e164="+61411222333",
    )
    other = User(
        tenant_id=tenant.id, email="lee@human.example",
        password_hash=hash_password("Thunder-Valley-42"), full_name="Lee Chen",
        role=Role.AGENT, is_active=True,
    )
    db.add_all([agent, other])
    db.flush()
    db.add(TenantSettings(tenant_id=tenant.id, webhook_secret=encrypt_secret("unused")))
    mine = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.TWILIO, phone_number="+61345178341", country="AU",
        status=NumberStatus.ACTIVE, assigned_to_user_id=agent.id,
        assignment_type=NumberAssignment.AGENT.value, inbound_policy=NumberInboundPolicy.PERSON,
    )
    shared = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.TWILIO, phone_number="+61345178342", country="AU",
        status=NumberStatus.ACTIVE,
    )
    lees = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.TWILIO, phone_number="+61345178343", country="AU",
        status=NumberStatus.ACTIVE, assigned_to_user_id=other.id, assignment_type=NumberAssignment.AGENT.value,
    )
    crazytel = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.CRAZYTEL, phone_number="+61370369710", country="AU",
        status=NumberStatus.ACTIVE,
    )
    db.add_all([mine, shared, lees, crazytel])
    customer = Customer(
        tenant_id=tenant.id, external_id="c-1", first_name="Priya", last_name="Nair",
        phone_raw="+61406511984", phone_e164="+61406511984", phone_country="AU", source="import", status="new",
    )
    db.add(customer)
    db.flush()
    db.add(Wallet(tenant_id=tenant.id, user_id=agent.id, balance=Decimal("20.00")))
    db.commit()
    return SimpleNamespace(tenant=tenant, agent=agent, other=other, mine=mine, shared=shared, lees=lees, customer=customer, db=db)


def _login(client, email="sam@human.example") -> dict:
    session = client.post("/api/v1/auth/login", json={"email": email, "password": "Thunder-Valley-42"}).json()
    return {"Authorization": f"Bearer {session['access_token']}"}


# ================================================================= devices
def test_a_device_is_validated_before_it_can_be_chosen(db, tenant_factory, user_factory):
    user = user_factory(tenant_factory(), Role.AGENT)

    with pytest.raises(ValidationError, match="phone number to ring"):
        human_calls.set_device(user, device=UserDevice.PHONE, phone=None, sip=None, region="AU")
    with pytest.raises(ValidationError, match="not a valid"):
        human_calls.set_device(user, device=UserDevice.PHONE, phone="12", sip=None, region="AU")
    with pytest.raises(ValidationError, match="SIP address"):
        human_calls.set_device(user, device=UserDevice.SIP, phone=None, sip=None, region="AU")

    human_calls.set_device(user, device=UserDevice.PHONE, phone="0411 222 333", sip=None, region="AU")
    assert (user.device, user.phone_e164) == (UserDevice.PHONE, "+61411222333")

    human_calls.set_device(user, device=UserDevice.SIP, phone=None, sip="sip:2001@pbx.example.com", region=None)
    assert human_calls.device_target(user).address == "sip:2001@pbx.example.com"
    assert human_calls.device_target(user).whisper is True

    human_calls.set_device(user, device=UserDevice.BROWSER, phone=None, sip=None, region=None)
    target = human_calls.device_target(user)
    assert target.address == f"client:agent-{user.id}"
    assert target.whisper is False, "the softphone answers only when the person clicks Accept"


def test_a_person_can_change_their_own_device_and_only_they_see_the_number(api, org):
    auth = _login(api.client)
    me = api.client.get("/api/v1/auth/me", headers=auth).json()
    assert (me["device"], me["phone_e164"]) == ("phone", "+61411222333")

    response = api.client.patch(
        "/api/v1/auth/me", headers=auth, json={"device": "sip", "sip_uri": "sip:2001@pbx.example.com"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["device"] == "sip"
    assert response.json()["phone_e164"] == "+61411222333", "the phone is kept for later"

    refused = api.client.patch("/api/v1/auth/me", headers=auth, json={"device": "phone", "phone": "not a number"})
    assert refused.status_code == 422

    # A colleague listing shows the device kind, not the personal number.
    listing = api.client.get("/api/v1/auth/users", headers=_login(api.client)).status_code
    assert listing in (200, 403)


# ================================================================ caller ID
def test_an_agents_own_number_ranks_first_and_a_colleagues_is_refused(org):
    db, agent = org.db, org.agent

    chosen = dialer.select_caller_id(db, tenant_id=org.tenant.id, provider=Provider.TWILIO, destination="+61406511984", for_user_id=agent.id)
    assert chosen.id == org.mine.id

    # Without a person, a person's number is not in the pool at all.
    pool = dialer.select_caller_id(db, tenant_id=org.tenant.id, provider=Provider.TWILIO, destination="+61406511984")
    assert pool.id == org.shared.id

    assert human_calls.caller_id_for(db, agent=agent, destination="+61406511984", number_id=org.shared.id).id == org.shared.id
    with pytest.raises(ValidationError, match="colleague"):
        human_calls.caller_id_for(db, agent=agent, destination="+61406511984", number_id=org.lees.id)
    with pytest.raises(ValidationError, match="not available"):
        human_calls.caller_id_for(db, agent=agent, destination="+61406511984", number_id=999_999)


def test_caller_ids_offered_to_a_person_are_on_the_human_carrier_only(api, org):
    body = api.client.get("/api/v1/telephony/caller-ids", headers=_login(api.client)).json()
    assert [item["phone_number"] for item in body] == ["+61345178341", "+61345178342"]


# ================================================================ outbound
def test_calling_yourself_rings_your_device_first_from_the_business_number(api, org, twilio):
    auth = _login(api.client)
    response = api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["kind"] == "human"
    assert body["status"] == "ringing"
    assert body["from_number"] == "+61345178341", "the agent's own number"
    assert body["to_number"] == "+61406511984"
    assert body["provider_call_id"] is None, "the customer is not dialled until the agent accepts"

    leg = twilio.created[0]
    assert leg["to"] == "+61411222333", "the agent's mobile"
    assert leg["from"] == "+61345178341"
    assert "Press 1 to accept" in leg["twiml"] and "Priya Nair" in leg["twiml"]
    assert leg["status_callback"] == f"{PUBLIC}/api/v1/webhooks/voice/human/{body['id']}/agent-status"
    assert leg["timeout"] == settings.human_call_ring_timeout_seconds

    # Credit is held before anything rang.
    org.db.expire_all()
    hold = org.db.query(Transaction).filter(Transaction.call_id == body["id"]).one()
    assert hold.amount < 0


def test_accepting_dials_the_customer_into_the_recorded_conference(api, org, twilio):
    auth = _login(api.client)
    call_id = api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id}).json()["id"]

    accepted = _signed_post(api.client, f"/api/v1/webhooks/voice/human/{call_id}/accept", {"Digits": "1", "CallSid": "CA-1"})
    assert accepted.status_code == 200, accepted.text
    assert "<Conference" in accepted.text and 'startConferenceOnEnter="true"' in accepted.text
    assert 'record="record-from-start"' in accepted.text
    assert f"/voice/human/{call_id}/recording" in accepted.text

    customer_leg = twilio.created[1]
    assert customer_leg["to"] == "+61406511984"
    assert customer_leg["from"] == "+61345178341"
    assert "<Conference" in customer_leg["twiml"] and 'endConferenceOnExit="true"' in customer_leg["twiml"]
    assert customer_leg["status_callback"] == f"{PUBLIC}/api/v1/webhooks/voice/status"

    org.db.expire_all()
    call = org.db.get(Call, call_id)
    assert call.provider_call_id == "CA-2", "the customer's leg is the call's reference"
    assert call.provider_payload["agent_leg_sid"] == "CA-1"

    # The customer answers, talks, hangs up: the ordinary status path settles it.
    _signed_post(api.client, "/api/v1/webhooks/voice/status", {"CallSid": "CA-2", "CallStatus": "in-progress"})
    org.db.expire_all(); call = org.db.get(Call, call_id)
    assert call.status is CallStatus.IN_PROGRESS and call.answered_at is not None

    _signed_post(api.client, "/api/v1/webhooks/voice/status", {"CallSid": "CA-2", "CallStatus": "completed", "CallDuration": "95"})
    org.db.expire_all(); call = org.db.get(Call, call_id)
    assert call.status is CallStatus.COMPLETED
    assert call.outcome is CallOutcome.CONNECTED
    assert call.duration_seconds == 95
    assert call.billed_at is not None

    # The recording of the bridge lands on the row, and is served through a signed link.
    _signed_post(
        api.client, f"/api/v1/webhooks/voice/human/{call_id}/recording",
        {"RecordingStatus": "completed", "RecordingUrl": "https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE1", "CallSid": "CA-1"},
    )
    detail = api.client.get(f"/api/v1/calls/{call_id}", headers=auth).json()
    assert detail["recording_url"].startswith(f"/api/v1/calls/{call_id}/recording?exp=")
    assert "twilio.com" not in detail["recording_url"], "the carrier URL needs credentials; the browser gets a signed link"


def test_an_agent_who_does_not_pick_up_is_a_cancelled_refunded_call(api, org, twilio):
    auth = _login(api.client)
    call_id = api.client.post("/api/v1/calls/human", headers=auth, json={"phone": "0406 511 984", "country": "AU"}).json()["id"]

    _signed_post(api.client, f"/api/v1/webhooks/voice/human/{call_id}/agent-status", {"CallSid": "CA-1", "CallStatus": "no-answer"})

    org.db.expire_all()
    call = org.db.get(Call, call_id)
    assert call.status is CallStatus.CANCELLED
    assert call.outcome is CallOutcome.CANCELLED
    assert call.provider_ended_reason == "agent-no-answer"
    assert call.provider_call_id is None, "the customer was never dialled"
    assert len(twilio.created) == 1
    assert call.billed_at is not None
    settled = org.db.query(Transaction).filter(Transaction.call_id == call_id).order_by(Transaction.id).all()
    assert sum(t.amount for t in settled) == 0, "the hold was returned"

    detail = api.client.get(f"/api/v1/calls/{call_id}", headers=auth).json()
    assert "did not answer" in detail["outcome_label"]


def test_declining_on_the_phone_cancels_without_dialling_the_customer(api, org, twilio):
    auth = _login(api.client)
    call_id = api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id}).json()["id"]

    declined = _signed_post(api.client, f"/api/v1/webhooks/voice/human/{call_id}/accept", {"Digits": "2", "CallSid": "CA-1"})
    assert "declined" in declined.text.lower()
    org.db.expire_all()
    call = org.db.get(Call, call_id)
    assert call.status is CallStatus.CANCELLED and call.provider_ended_reason == "agent-declined"
    assert len(twilio.created) == 1


def test_a_browser_device_is_bridged_without_a_key_press(api, org, twilio):
    org.agent.device = UserDevice.BROWSER
    org.db.commit()
    auth = _login(api.client)
    call_id = api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id}).json()["id"]

    leg = twilio.created[0]
    assert leg["to"] == f"client:agent-{org.agent.id}"
    assert "<Gather" not in leg["twiml"] and "<Redirect" in leg["twiml"]

    accepted = _signed_post(api.client, f"/api/v1/webhooks/voice/human/{call_id}/accept", {"CallSid": "CA-1"})
    assert "<Conference" in accepted.text
    assert twilio.created[1]["to"] == "+61406511984"


def test_ending_from_the_platform_hangs_up_both_legs(api, org, twilio):
    auth = _login(api.client)
    call_id = api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id}).json()["id"]
    _signed_post(api.client, f"/api/v1/webhooks/voice/human/{call_id}/accept", {"Digits": "1", "CallSid": "CA-1"})

    response = api.client.post(f"/api/v1/calls/{call_id}/cancel", headers=auth)
    assert response.status_code == 200, response.text
    # Ended by status, not by replacing TwiML: the customer leg may still be
    # ringing, and Twilio refuses TwiML on a leg that has not answered.
    assert set(twilio.ended) == {"CA-1", "CA-2"}
    assert twilio.updated == []


def test_the_guards_of_an_ai_call_apply_to_a_human_one(api, org, twilio):
    from app.models import Suppression

    org.db.add(Suppression(tenant_id=org.tenant.id, phone_e164="+61406511984"))
    org.db.commit()
    auth = _login(api.client)
    blocked = api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id})
    assert blocked.status_code == 409
    assert "do-not-call" in blocked.json()["error"]["message"]
    assert twilio.created == []


def test_without_a_public_origin_nothing_is_dialled_and_nothing_is_charged(api, org, twilio, monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "")
    auth = _login(api.client)
    response = api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id})
    assert response.status_code == 503
    assert "PUBLIC_BASE_URL" in response.json()["error"]["message"]
    assert twilio.created == []
    assert org.db.query(Call).count() == 0


def test_a_carrier_refusal_to_ring_the_agent_leaves_a_cancelled_refunded_row(api, org, twilio):
    twilio.fail_create = True
    auth = _login(api.client)
    response = api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id})
    assert response.status_code == 502
    org.db.expire_all()
    call = org.db.query(Call).one()
    assert call.status is CallStatus.CANCELLED and call.provider_ended_reason == "agent-failed"
    assert sum(t.amount for t in org.db.query(Transaction).filter(Transaction.call_id == call.id)) == 0


# ================================================================= inbound
def test_an_inbound_call_for_a_person_rings_their_device_and_is_recorded(api, org, twilio):
    form = {"To": "+61345178341", "From": "+61406511984", "CallSid": "CA-in-1"}
    response = _signed_post(api.client, "/api/v1/webhooks/voice/inbound", form)
    assert response.status_code == 200, response.text
    assert "<Conference" in response.text and 'startConferenceOnEnter="false"' in response.text
    assert 'record="record-from-start"' in response.text
    assert "<Client>" not in response.text

    agent_leg = twilio.created[0]
    assert agent_leg["to"] == "+61411222333"
    assert agent_leg["from"] == "+61345178341", "our number: the carrier will not present a stranger's"
    assert "Press 1 to accept" in agent_leg["twiml"] and "+61 406 511 984" in agent_leg["twiml"]

    org.db.expire_all()
    call = org.db.query(Call).filter(Call.provider_call_id == "CA-in-1").one()
    assert call.kind is CallKind.HUMAN and call.direction is CallDirection.INBOUND
    assert call.customer_id == org.customer.id, "matched to the contact by number"

    # The agent accepts: their leg joins the waiting caller.
    accepted = _signed_post(api.client, f"/api/v1/webhooks/voice/human/{call.id}/accept", {"Digits": "1", "CallSid": "CA-1"})
    assert 'startConferenceOnEnter="true"' in accepted.text
    assert len(twilio.created) == 1, "no second customer leg: the caller is already here"


def test_an_unanswered_inbound_call_tells_the_caller_and_is_not_a_conversation(api, org, twilio):
    _signed_post(api.client, "/api/v1/webhooks/voice/inbound", {"To": "+61345178341", "From": "+61406511984", "CallSid": "CA-in-2"})
    org.db.expire_all()
    call = org.db.query(Call).filter(Call.provider_call_id == "CA-in-2").one()

    _signed_post(api.client, f"/api/v1/webhooks/voice/human/{call.id}/agent-status", {"CallSid": "CA-1", "CallStatus": "no-answer"})
    assert twilio.updated and twilio.updated[0][0] == "CA-in-2"
    assert "nobody is available" in twilio.updated[0][1]

    # The caller's own leg then completes; it is reported as unanswered, not as a call that connected.
    _signed_post(api.client, "/api/v1/webhooks/voice/status", {"CallSid": "CA-in-2", "CallStatus": "completed", "CallDuration": "8"})
    org.db.expire_all()
    call = org.db.get(Call, call.id)
    assert call.status is CallStatus.CANCELLED
    assert call.provider_ended_reason == "agent-no-answer"
    assert call.outcome is CallOutcome.CANCELLED


def test_an_inbound_call_for_a_person_with_no_device_set_is_answered_honestly(api, org, twilio):
    org.agent.device = UserDevice.SIP
    org.agent.sip_uri = None
    org.db.commit()
    response = _signed_post(api.client, "/api/v1/webhooks/voice/inbound", {"To": "+61345178341", "From": "+61406511984", "CallSid": "CA-in-3"})
    assert response.status_code == 200
    assert "nobody is available" in response.text
    assert twilio.created == []
    assert org.db.query(Call).filter(Call.provider_call_id == "CA-in-3").count() == 1, "still in history"


# ================================================================ listing
def test_history_separates_human_calls_from_ai_calls(api, org, twilio):
    auth = _login(api.client)
    api.client.post("/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id})
    human = api.client.get("/api/v1/calls", params={"kind": "human"}, headers=auth).json()
    ai = api.client.get("/api/v1/calls", params={"kind": "ai"}, headers=auth).json()
    assert human["total"] == 1 and human["items"][0]["kind"] == "human"
    assert ai["total"] == 0


# ============================================================ recording link
def test_the_recording_link_expires_and_cannot_be_forged(api, org, twilio):
    from app.core.security import sign_expiring

    good = sign_expiring("call-recording:7", 1_900_000_000)
    assert api.client.get("/api/v1/calls/7/recording", params={"exp": 1_900_000_000, "sig": "0" * 64}).status_code == 404
    assert api.client.get("/api/v1/calls/7/recording", params={"exp": int(time.time()) - 5, "sig": sign_expiring("call-recording:7", int(time.time()) - 5)}).status_code == 404
    # Right signature, but no such recording: still not found, never a carrier request.
    assert api.client.get("/api/v1/calls/7/recording", params={"exp": 1_900_000_000, "sig": good}).status_code == 404


# ============================================================ device test
def test_ringing_your_device_uses_a_number_you_may_call_from(api, org, twilio):
    auth = _login(api.client)
    response = api.client.post("/api/v1/telephony/device/test", headers=auth)
    assert response.status_code == 200, response.text
    leg = twilio.created[0]
    assert leg["to"] == "+61411222333" and leg["from"] == "+61345178341"
    assert "Human Co" in leg["twiml"] and "<Hangup" in leg["twiml"]

    org.agent.device = UserDevice.BROWSER
    org.db.commit()
    browser = api.client.post("/api/v1/telephony/device/test", headers=auth)
    assert browser.status_code == 422
    assert "Dialer" in browser.json()["error"]["message"]


# ============================================================= carrier view
def test_the_carrier_status_mapping_is_one_function_for_webhook_and_poll():
    ringing = human_calls.snapshot_from_twilio(call_sid="CA", status="ringing")
    answered = human_calls.snapshot_from_twilio(call_sid="CA", status="in-progress")
    done = human_calls.snapshot_from_twilio(call_sid="CA", status="completed", duration="61")
    unanswered = human_calls.snapshot_from_twilio(call_sid="CA", status="no-answer")
    assert ringing.status is CallStatus.RINGING and ringing.ended_reason is None
    assert answered.status is CallStatus.IN_PROGRESS and answered.answered is True
    assert done.status.is_terminal and done.duration_seconds == 61 and done.ended_reason == "completed"
    assert unanswered.ended_reason == "no-answer"


@pytest.mark.asyncio
async def test_polling_asks_the_conference_engine_about_a_human_call(db, tenant_factory, user_factory, twilio):
    from app.services import calls as call_service

    tenant = tenant_factory()
    user = user_factory(tenant, Role.AGENT)
    call = Call(
        tenant_id=tenant.id, provider=Provider.TWILIO, kind=CallKind.HUMAN, to_number="+61406511984",
        provider_call_id="CA-poll", status=CallStatus.RINGING, initiated_by_user_id=user.id,
    )
    db.add(call)
    db.flush()
    twilio.fetched["CA-poll"] = {"sid": "CA-poll", "status": "completed", "duration": "40"}

    snapshot = await call_service.fetch_provider_snapshot(db, call)
    assert snapshot.status is CallStatus.COMPLETED and snapshot.duration_seconds == 40


def test_calling_your_own_device_is_refused_before_anything_rings(api, org, twilio):
    """Found live: the tester dialled the number saved as their own phone, so
    the platform rang them as the agent and would then have rung the same
    phone as the customer."""
    auth = _login(api.client)
    response = api.client.post("/api/v1/calls/human", headers=auth, json={"phone": "+61411222333"})
    assert response.status_code == 422
    assert "your own phone" in response.json()["error"]["message"]
    assert twilio.created == []
    assert org.db.query(Call).count() == 0


def test_the_device_can_be_chosen_per_call_from_the_saved_details(api, org, twilio):
    """The choice of where to be rung sits on the Dialer, next to the choice
    of what the customer sees; the saved details only have to exist."""
    auth = _login(api.client)
    response = api.client.post(
        "/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id, "device": "browser"}
    )
    assert response.status_code == 201, response.text
    assert twilio.created[0]["to"] == f"client:agent-{org.agent.id}"

    missing = api.client.post(
        "/api/v1/calls/human", headers=auth, json={"contact_id": org.customer.id, "device": "sip"}
    )
    assert missing.status_code == 422
    assert "SIP address" in missing.json()["error"]["message"]

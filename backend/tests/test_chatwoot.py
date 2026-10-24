"""Chatwoot inbox: the shapes Chatwoot actually sends and receives.

What was wrong: the conversation mapper read the inbox class from the top of
the conversation while Chatwoot puts it under ``meta`` (every WhatsApp chat
was labelled "Other channel"); the webhook handler looked for a ``contact``
wrapper that Chatwoot never sends (no contact was ever created); the signature
check expected a bare HMAC of the body while Chatwoot sends ``sha256=`` over
``timestamp.body`` (every real delivery was rejected); the webhook secret could
not be entered anywhere; and the client called a tenant-supplied host with a
bare HTTP client, outside the egress guard every other tenant URL goes through.

Shapes here follow Chatwoot's own serialisers
(``api/v1/conversations/partials/_conversation.json.jbuilder``,
``api/v1/models/_message.json.jbuilder``, ``Contact#webhook_data``,
``Webhooks::Trigger``).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.errors import AppError, ProviderError, ValidationError
from app.core.http import EgressBlockedError, FetchResult
from app.models import Customer, Role, TenantSettings
from app.services import chatwoot as chatwoot_service

SECRET = "cw-webhook-secret"


# ------------------------------------------------------------------ mapping
def _conversation(channel: str, **overrides) -> dict:
    item = {
        "meta": {
            "sender": {
                "id": 7,
                "name": "Priya Nair",
                "phone_number": "+61406511984",
                "email": "priya@example.com",
                "type": "contact",
            },
            "channel": channel,
            "assignee": None,
        },
        "id": 42,
        "inbox_id": 3,
        "status": "open",
        "timestamp": 1_758_400_000,
        "unread_count": 2,
        "last_non_activity_message": {"content": "Is the offer still on?", "message_type": 0},
    }
    item.update(overrides)
    return item


@pytest.mark.parametrize(
    "inbox_class, expected",
    [
        ("Channel::Whatsapp", "whatsapp"),
        ("Channel::FacebookPage", "messenger"),
        ("Channel::Instagram", "instagram"),
        ("Channel::WebWidget", "web"),
        ("Channel::Email", "email"),
        ("Channel::TwilioSms", "sms"),
        ("Channel::Api", "other"),
    ],
)
def test_channel_is_read_from_the_conversation_meta(inbox_class, expected):
    conversation = chatwoot_service._conversation(_conversation(inbox_class))
    assert conversation.channel == expected
    assert conversation.contact_name == "Priya Nair"
    assert conversation.contact_phone == "+61406511984"
    assert conversation.last_message == "Is the offer still on?"
    assert conversation.unread_count == 2
    assert conversation.last_activity_at is not None


def test_message_author_follows_chatwoot_message_type_integers():
    incoming = chatwoot_service._message(
        {"id": 1, "content": "hi", "message_type": 0, "sender": {"type": "contact", "name": "Priya"}, "created_at": 1_758_400_000}
    )
    outgoing = chatwoot_service._message(
        {"id": 2, "content": "hello", "message_type": 1, "sender": {"type": "user", "name": "Sam"}, "private": False}
    )
    bot = chatwoot_service._message(
        {"id": 3, "content": "auto", "message_type": 1, "sender": {"type": "agent_bot", "name": "Bot"}}
    )
    assert (incoming.author, incoming.author_name) == ("contact", "Priya")
    assert (outgoing.author, outgoing.author_name) == ("agent", "Sam")
    assert bot.author == "bot"


# ------------------------------------------------------------------- client
@pytest.fixture
def allow_chatwoot_host(monkeypatch):
    from app.core import http as egress

    monkeypatch.setattr(settings, "outbound_http_allowed_hosts", ["app.chatwoot.com"])
    monkeypatch.setattr(egress, "_resolve", lambda host: ["93.184.216.34"])


@pytest.fixture
def transport(monkeypatch):
    """Replace the validated fetch with a recorder; the guard itself is tested in test_security_controls."""
    calls: list[dict] = []
    responses: list[FetchResult] = []

    async def fake_fetch(url, *, method="GET", headers=None, params=None, json_body=None, timeout=None):
        calls.append({"url": url, "method": method, "headers": headers, "params": params, "json": json_body})
        return responses.pop(0)

    monkeypatch.setattr(chatwoot_service, "fetch", fake_fetch)
    return SimpleNamespace(calls=calls, responses=responses)


def _result(status: int, payload) -> FetchResult:
    return FetchResult(status_code=status, headers={}, text=json.dumps(payload), url="https://app.chatwoot.com")


@pytest.mark.asyncio
async def test_client_lists_conversations_under_the_account_with_the_token_header(transport):
    config = chatwoot_service.ChatwootConfig("https://app.chatwoot.com", "12", "tok-abc")
    transport.responses.append(
        _result(200, {"data": {"meta": {"mine_count": 1, "unassigned_count": 3}, "payload": [_conversation("Channel::Whatsapp")]}})
    )

    conversations = await chatwoot_service.ChatwootClient(config).list_conversations(status="open", page=2)

    call = transport.calls[0]
    assert call["url"] == "https://app.chatwoot.com/api/v1/accounts/12/conversations"
    assert call["headers"]["api_access_token"] == "tok-abc"
    assert call["params"] == {"status": "open", "page": 2}
    assert [item.channel for item in conversations] == ["whatsapp"]


@pytest.mark.asyncio
async def test_client_sends_an_outgoing_message_and_returns_what_chatwoot_stored(transport):
    config = chatwoot_service.ChatwootConfig("https://app.chatwoot.com", "12", "tok-abc")
    transport.responses.append(
        _result(200, {"id": 901, "content": "On its way", "message_type": 1, "sender": {"type": "user", "name": "Sam"}, "private": False})
    )

    message = await chatwoot_service.ChatwootClient(config).send_message(42, content="  On its way  ")

    call = transport.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/accounts/12/conversations/42/messages")
    assert call["json"] == {"content": "On its way", "message_type": "outgoing", "private": False}
    assert (message.id, message.author) == (901, "agent")


@pytest.mark.asyncio
async def test_client_reports_a_rejected_token_as_a_provider_error(transport):
    config = chatwoot_service.ChatwootConfig("https://app.chatwoot.com", "12", "bad")
    transport.responses.append(_result(401, {"error": "Unauthorized"}))

    with pytest.raises(ProviderError) as excinfo:
        await chatwoot_service.ChatwootClient(config).verify()
    assert "access token" in str(excinfo.value)


@pytest.mark.asyncio
async def test_client_requests_go_through_the_egress_guard(monkeypatch):
    """A Chatwoot host that is not allowlisted is refused before any bytes leave."""
    monkeypatch.setattr(settings, "outbound_http_allowed_hosts", ["crm.example.com"])
    config = chatwoot_service.ChatwootConfig("https://chat.internal.example", "12", "tok")

    with pytest.raises(EgressBlockedError):
        await chatwoot_service.ChatwootClient(config).verify()


def test_base_url_must_be_an_https_origin_on_the_allowlist(allow_chatwoot_host, monkeypatch):
    assert chatwoot_service.validate_base_url(" https://app.chatwoot.com/ ") == "https://app.chatwoot.com"

    with pytest.raises(ValidationError):
        chatwoot_service.validate_base_url("http://app.chatwoot.com")
    with pytest.raises(ValidationError):
        chatwoot_service.validate_base_url("https://app.chatwoot.com/app/accounts/1")
    with pytest.raises(EgressBlockedError):
        chatwoot_service.validate_base_url("https://chat.somewhere-else.example")


# ------------------------------------------------------------------ webhook
@pytest.fixture
def org(api):
    from app.core.security import encrypt_secret, hash_password
    from app.models import Tenant, TenantStatus, User

    db = api.db
    tenant = Tenant(name="Inbox Co", slug="inbox-co", status=TenantStatus.ACTIVE)
    db.add(tenant)
    db.flush()
    db.add(
        User(
            tenant_id=tenant.id, email="owner@inbox.example",
            password_hash=hash_password("Thunder-Valley-42"),
            full_name="Owner", role=Role.ADMIN, is_active=True,
        )
    )
    db.add(TenantSettings(tenant_id=tenant.id, chatwoot_webhook_secret=encrypt_secret(SECRET)))
    other = Tenant(name="Other Co", slug="other-co", status=TenantStatus.ACTIVE)
    db.add(other)
    db.flush()
    db.add(TenantSettings(tenant_id=other.id, chatwoot_webhook_secret=encrypt_secret("someone-elses")))
    db.commit()
    return SimpleNamespace(tenant=tenant, other=other, db=db)


def _signed(payload: dict, secret: str = SECRET, timestamp: int | None = None) -> tuple[bytes, dict]:
    """Exactly what ``Webhooks::Trigger`` sends."""
    body = json.dumps(payload).encode()
    ts = str(timestamp if timestamp is not None else int(time.time()))
    digest = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {
        "content-type": "application/json",
        "x-chatwoot-signature": f"sha256={digest}",
        "x-chatwoot-timestamp": ts,
        "x-chatwoot-delivery": "d-1",
    }


def _contact_event(event: str, **overrides) -> dict:
    """``Contact#webhook_data`` merged with ``event`` — the contact is not wrapped."""
    payload = {
        "event": event,
        "id": 7,
        "name": "Priya Nair",
        "phone_number": "+61406511984",
        "email": "priya@example.com",
        "identifier": None,
        "avatar": "",
        "thumbnail": "",
        "blocked": False,
        "additional_attributes": {},
        "custom_attributes": {},
        "account": {"id": 12, "name": "Inbox Co"},
    }
    payload.update(overrides)
    return payload


def test_contact_created_creates_the_contact_for_the_right_tenant(api, org):
    body, headers = _signed(_contact_event("contact_created"))
    response = api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=headers)
    assert response.status_code == 200, response.text

    org.db.expire_all()
    rows = org.db.query(Customer).all()
    assert len(rows) == 1
    customer = rows[0]
    assert customer.tenant_id == org.tenant.id
    assert customer.external_id == "chatwoot-7"
    assert (customer.first_name, customer.last_name) == ("Priya", "Nair")
    assert customer.phone_e164 == "+61406511984"
    assert customer.email == "priya@example.com"
    assert customer.source == "chatwoot"


def test_contact_updated_renames_a_chatwoot_owned_contact(api, org):
    body, headers = _signed(_contact_event("contact_created"))
    api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=headers)
    body, headers = _signed(
        _contact_event("contact_updated", name="Priya Nair-Shah", changed_attributes=[{"name": {"previous_value": "Priya Nair", "current_value": "Priya Nair-Shah"}}])
    )
    response = api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=headers)
    assert response.status_code == 200, response.text

    org.db.expire_all()
    rows = org.db.query(Customer).all()
    assert len(rows) == 1
    assert (rows[0].first_name, rows[0].last_name) == ("Priya", "Nair-Shah")


def test_a_known_phone_is_enriched_not_duplicated(api, org):
    """An imported contact with the same number stays one record; blanks are filled, names kept."""
    org.db.add(
        Customer(
            tenant_id=org.tenant.id, external_id="crm-1001", first_name="P.", last_name="Nair",
            phone_raw="0406511984", phone_e164="+61406511984", phone_country="AU",
            source="import", status="contacted",
        )
    )
    org.db.commit()

    body, headers = _signed(_contact_event("contact_created"))
    api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=headers)

    org.db.expire_all()
    rows = org.db.query(Customer).all()
    assert len(rows) == 1
    assert rows[0].external_id == "crm-1001"
    assert (rows[0].first_name, rows[0].last_name) == ("P.", "Nair")
    assert rows[0].email == "priya@example.com"
    assert rows[0].status == "contacted"


def test_a_contact_without_a_phone_is_left_in_chatwoot(api, org):
    body, headers = _signed(_contact_event("contact_created", phone_number=None))
    response = api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=headers)
    assert response.status_code == 200
    assert org.db.query(Customer).count() == 0


def test_another_tenants_secret_does_not_verify(api, org):
    body, headers = _signed(_contact_event("contact_created"), secret="someone-elses")
    response = api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=headers)
    assert response.status_code == 401
    assert org.db.query(Customer).count() == 0


def test_an_unsigned_or_stale_delivery_is_rejected(api, org):
    body, headers = _signed(_contact_event("contact_created"))
    unsigned = {key: value for key, value in headers.items() if not key.startswith("x-chatwoot-sig")}
    assert api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=unsigned).status_code == 401

    body, headers = _signed(_contact_event("contact_created"), timestamp=int(time.time()) - 3600)
    assert api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=headers).status_code == 401
    assert org.db.query(Customer).count() == 0


def test_an_unknown_tenant_is_not_distinguishable_from_a_bad_signature(api, org):
    body, headers = _signed(_contact_event("contact_created"))
    assert api.client.post("/api/v1/webhooks/chatwoot/999999", content=body, headers=headers).status_code == 401


# ----------------------------------------------------------------- settings
def _login(client, email: str) -> dict:
    response = client.post("/api/v1/auth/login", json={"email": email, "password": "Thunder-Valley-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_settings_show_the_webhook_address_and_store_the_secret(api, org, allow_chatwoot_host, monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://api.example.com")
    auth = _login(api.client, "owner@inbox.example")

    current = api.client.get("/api/v1/settings", headers=auth).json()
    assert current["chatwoot_webhook_url"] == f"https://api.example.com/api/v1/webhooks/chatwoot/{org.tenant.id}"
    assert current["chatwoot_webhook_secret_set"] is True

    response = api.client.put(
        "/api/v1/settings",
        headers=auth,
        json={"chatwoot_url": "https://app.chatwoot.com/", "chatwoot_account_id": "12", "chatwoot_webhook_secret": "fresh"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["chatwoot_url"] == "https://app.chatwoot.com"
    assert "fresh" not in response.text

    # The new secret is the one deliveries are checked against.
    body, headers = _signed(_contact_event("contact_created"), secret="fresh")
    assert api.client.post(f"/api/v1/webhooks/chatwoot/{org.tenant.id}", content=body, headers=headers).status_code == 200


def test_settings_refuse_a_chatwoot_host_the_deployment_will_not_call(api, org, monkeypatch):
    monkeypatch.setattr(settings, "outbound_http_allowed_hosts", ["crm.example.com"])
    auth = _login(api.client, "owner@inbox.example")

    response = api.client.put("/api/v1/settings", headers=auth, json={"chatwoot_url": "https://chat.elsewhere.example"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "egress_blocked"


def test_settings_without_a_public_origin_show_no_webhook_address(api, org, monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "")
    auth = _login(api.client, "owner@inbox.example")
    assert api.client.get("/api/v1/settings", headers=auth).json()["chatwoot_webhook_url"] == ""


def test_app_error_is_the_base_of_the_egress_error():
    # The inbox surfaces an allowlist refusal as the same error family as any
    # other tenant-URL refusal, so the UI can show its message verbatim.
    assert issubclass(EgressBlockedError, AppError)

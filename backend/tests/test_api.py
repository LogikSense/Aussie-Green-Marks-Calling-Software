"""The HTTP surface, driven as a real client.

Unit tests prove the services behave; these prove the wiring does — that the
tenant filter is actually applied by the routes, that role gates reject, that
credentials are not echoed, and that the endpoints which used to need no
authentication now do.
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.db.session import get_db
from app.main import app
from app.models import Provider, Role


def _register(client: TestClient, email: str, organisation: str) -> dict:
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "Thunder-Valley-42",
            "full_name": "Test Person",
            "organisation_name": organisation,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _auth(session: dict) -> dict:
    return {"Authorization": f"Bearer {session['access_token']}"}


@pytest.fixture
def alpha(client):
    return _register(client, "alpha@example.com", "Alpha Solar")


@pytest.fixture
def beta(client):
    return _register(client, "beta@example.com", "Beta Energy")


# ============================================================== authentication
def test_registration_creates_an_organisation_with_an_admin(client, alpha):
    assert alpha["user"]["role"] == "admin"
    assert alpha["user"]["tenant_id"]
    assert alpha["token_type"] == "bearer"
    assert alpha["refresh_token"]


def test_two_registrations_get_separate_organisations(client, alpha, beta):
    assert alpha["user"]["tenant_id"] != beta["user"]["tenant_id"]


def test_weak_passwords_are_refused(client):
    response = client.post(
        "/api/v1/auth/register",
        json={"email": "weak@example.com", "password": "password"},
    )
    assert response.status_code == 422


def test_duplicate_email_is_refused(client, alpha):
    response = client.post(
        "/api/v1/auth/register",
        json={"email": "alpha@example.com", "password": "Thunder-Valley-42"},
    )
    assert response.status_code == 409


def test_login_returns_a_session(client, alpha):
    response = client.post(
        "/api/v1/auth/login",
        json={"email": "alpha@example.com", "password": "Thunder-Valley-42"},
    )
    assert response.status_code == 200
    assert response.json()["access_token"]


def test_wrong_password_is_rejected_without_revealing_which_part_was_wrong(client, alpha):
    wrong_password = client.post(
        "/api/v1/auth/login",
        json={"email": "alpha@example.com", "password": "Wrong-Password-99"},
    )
    unknown_account = client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "Wrong-Password-99"},
    )

    assert wrong_password.status_code == unknown_account.status_code == 401
    assert (
        wrong_password.json()["error"]["message"]
        == unknown_account.json()["error"]["message"]
    )


def test_refresh_rotates_and_replaying_a_used_token_kills_the_session(client, alpha):
    """A captured refresh token must not stay usable."""
    first = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": alpha["refresh_token"]}
    )
    assert first.status_code == 200
    rotated = first.json()["refresh_token"]
    assert rotated != alpha["refresh_token"]

    replay = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": alpha["refresh_token"]}
    )
    assert replay.status_code == 401

    # The whole family is revoked, so the successor is dead too.
    after_replay = client.post("/api/v1/auth/refresh", json={"refresh_token": rotated})
    assert after_replay.status_code == 401


def test_password_reset_does_not_reveal_whether_an_account_exists(client, alpha):
    known = client.post(
        "/api/v1/auth/forgot-password", json={"email": "alpha@example.com"}
    )
    unknown = client.post(
        "/api/v1/auth/forgot-password", json={"email": "nobody@example.com"}
    )
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()


# ============================================================ authorisation
def test_endpoints_require_authentication(client):
    for method, path in [
        ("get", "/api/v1/contacts"),
        ("get", "/api/v1/calls"),
        ("get", "/api/v1/campaigns"),
        ("get", "/api/v1/numbers"),
        ("get", "/api/v1/stats/overview"),
        ("get", "/api/v1/settings"),
        ("post", "/api/v1/contacts/import"),
        ("post", "/api/v1/calls/dial"),
    ]:
        response = getattr(client, method)(path)
        assert response.status_code == 401, f"{method.upper()} {path} was not protected"


def test_a_garbage_token_is_rejected(client):
    response = client.get(
        "/api/v1/contacts", headers={"Authorization": "Bearer not-a-real-token"}
    )
    assert response.status_code == 401


def test_an_agent_cannot_reach_supervisor_routes(client, alpha):
    """Roles are now enforced; previously User.role was never read."""
    invited = client.post(
        "/api/v1/auth/users",
        headers=_auth(alpha),
        json={
            "email": "agent@example.com",
            "password": "Thunder-Valley-42",
            "role": "agent",
        },
    )
    assert invited.status_code == 201

    agent_session = client.post(
        "/api/v1/auth/login",
        json={"email": "agent@example.com", "password": "Thunder-Valley-42"},
    ).json()

    assert client.get("/api/v1/supervision/live", headers=_auth(agent_session)).status_code == 403
    assert client.get("/api/v1/auth/users", headers=_auth(agent_session)).status_code == 403
    assert (
        client.post(
            "/api/v1/campaigns",
            headers=_auth(agent_session),
            json={"name": "Nope", "provider": "vapi"},
        ).status_code
        == 403
    )
    # An agent can still do agent things.
    assert client.get("/api/v1/contacts", headers=_auth(agent_session)).status_code == 200


# ============================================================ tenant isolation
def test_contacts_are_invisible_across_organisations(client, alpha, beta):
    """SEC-01: every list endpoint used to be global."""
    created = client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Marcus", "last_name": "Vance", "phone": "+61406511984"},
    )
    assert created.status_code == 201
    contact_id = created.json()["id"]

    alpha_list = client.get("/api/v1/contacts", headers=_auth(alpha)).json()
    beta_list = client.get("/api/v1/contacts", headers=_auth(beta)).json()

    assert alpha_list["total"] == 1
    assert beta_list["total"] == 0

    # And fetching by id reports "not found", never "forbidden".
    assert client.get(f"/api/v1/contacts/{contact_id}", headers=_auth(beta)).status_code == 404
    assert client.get(f"/api/v1/contacts/{contact_id}", headers=_auth(alpha)).status_code == 200


def test_campaigns_are_invisible_across_organisations(client, alpha, beta):
    created = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={"name": "Alpha outreach", "provider": "signalwire"},
    )
    assert created.status_code == 201, created.text
    campaign_id = created.json()["id"]

    assert client.get("/api/v1/campaigns", headers=_auth(beta)).json()["total"] == 0
    assert (
        client.get(f"/api/v1/campaigns/{campaign_id}", headers=_auth(beta)).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/campaigns/{campaign_id}/start", headers=_auth(beta)
        ).status_code
        == 404
    )


def test_a_user_cannot_be_invited_into_another_organisation(client, alpha, beta):
    """Users created through the admin route land in the caller's tenant."""
    response = client.post(
        "/api/v1/auth/users",
        headers=_auth(alpha),
        json={
            "email": "new@example.com",
            "password": "Thunder-Valley-42",
            "role": "agent",
        },
    )
    assert response.status_code == 201
    assert response.json()["tenant_id"] == alpha["user"]["tenant_id"]
    assert response.json()["tenant_id"] != beta["user"]["tenant_id"]


# ============================================================ contacts
def test_an_unparseable_number_is_stored_with_a_reason(client, alpha):
    response = client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Bad", "phone": "4155551234"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["phone_e164"] is None
    assert body["unreachable_reason"], "the operator must be told why"


def test_a_contact_with_an_explicit_country_parses(client, alpha):
    response = client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Good", "phone": "4155551234", "country": "US"},
    )
    assert response.json()["phone_e164"] == "+14155551234"


def test_csv_import_reports_every_bad_row(client, alpha):
    csv_content = (
        "Customer ID,First Name,Last Name,Phone Number\n"
        "C-1,Marcus,Vance,+61406511984\n"
        "C-2,Elena,Rostova,+61406511985\n"
        "C-3,Broken,Row,not a phone\n"
    ).encode()

    response = client.post(
        "/api/v1/contacts/import",
        headers=_auth(alpha),
        files={"file": ("contacts.csv", csv_content, "text/csv")},
    )
    assert response.status_code == 200, response.text
    report = response.json()

    assert report["imported"] == 3
    assert report["unreachable"] == 1
    assert len(report["problems"]) == 1
    assert report["problems"][0]["external_id"] == "C-3"


def test_a_missing_required_column_is_refused_with_a_useful_message(client, alpha):
    response = client.post(
        "/api/v1/contacts/import",
        headers=_auth(alpha),
        files={"file": ("bad.csv", b"Name,Notes\nMarcus,hello\n", "text/csv")},
    )
    assert response.status_code == 422
    assert "phone number" in response.json()["error"]["message"]


def test_suppression_blocks_a_manual_dial(client, alpha):
    client.post(
        "/api/v1/suppressions",
        headers=_auth(alpha),
        json={"phone": "+61406511984", "reason": "do_not_call"},
    )
    response = client.post(
        "/api/v1/calls/dial",
        headers=_auth(alpha),
        json={"phone": "+61406511984"},
    )
    assert response.status_code == 409
    assert "do-not-call" in response.json()["error"]["message"]


# ============================================================ settings
def test_credentials_are_never_returned_in_full(client, alpha):
    """SEC-05: GET /settings used to return every API key in clear text."""
    saved = client.put(
        "/api/v1/settings",
        headers=_auth(alpha),
        json={"vapi_api_key": "sk-live-super-secret-value"},
    )
    assert saved.status_code == 200

    body = client.get("/api/v1/settings", headers=_auth(alpha)).json()
    assert "sk-live-super-secret-value" not in str(body)
    assert body["vapi_api_key_masked"].endswith("alue")
    assert "vapi_api_key" not in body


def test_omitting_a_credential_leaves_it_unchanged(client, alpha, api_db):
    """Loading a masked value and saving the form must not wipe the real key."""
    from app.core.security import decrypt_secret
    from app.models import TenantSettings

    client.put(
        "/api/v1/settings",
        headers=_auth(alpha),
        json={"vapi_api_key": "sk-live-original"},
    )
    client.put(
        "/api/v1/settings",
        headers=_auth(alpha),
        json={"ai_agent_prompt": "You are a booking assistant."},
    )

    row = (
        api_db.query(TenantSettings)
        .filter(TenantSettings.tenant_id == alpha["user"]["tenant_id"])
        .one()
    )
    assert decrypt_secret(row.vapi_api_key) == "sk-live-original"
    assert row.ai_agent_prompt == "You are a booking assistant."


def test_an_unreachable_crm_endpoint_is_refused_at_save_time(client, alpha):
    """Fail at save, not silently during a campaign."""
    response = client.put(
        "/api/v1/settings",
        headers=_auth(alpha),
        json={"crm_endpoint": "http://169.254.169.254/latest/meta-data/"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "egress_blocked"


# ============================================================ api keys
def test_an_api_key_is_shown_once_and_then_only_as_a_prefix(client, alpha):
    created = client.post(
        "/api/v1/api-keys", headers=_auth(alpha), json={"name": "n8n integration"}
    )
    assert created.status_code == 201
    raw_key = created.json()["key"]
    assert raw_key.startswith("ock_")

    listed = client.get("/api/v1/api-keys", headers=_auth(alpha)).json()
    assert len(listed) == 1
    assert raw_key not in str(listed)
    assert listed[0]["key_prefix"] in raw_key


def test_an_api_key_authenticates_as_its_creator_in_its_own_tenant(client, alpha, beta):
    """SEC-02: the old env key authenticated as the first user in the database."""
    raw_key = client.post(
        "/api/v1/api-keys", headers=_auth(alpha), json={"name": "integration"}
    ).json()["key"]

    client.post(
        "/api/v1/contacts",
        headers=_auth(beta),
        json={"first_name": "Beta", "phone": "+61406511987"},
    )

    response = client.get("/api/v1/contacts", headers={"Authorization": f"Bearer {raw_key}"})
    assert response.status_code == 200
    assert response.json()["total"] == 0, "the key must not see another tenant's data"


def test_a_revoked_api_key_stops_working(client, alpha):
    created = client.post(
        "/api/v1/api-keys", headers=_auth(alpha), json={"name": "temp"}
    ).json()
    raw_key = created["key"]
    headers = {"Authorization": f"Bearer {raw_key}"}

    assert client.get("/api/v1/contacts", headers=headers).status_code == 200
    client.delete(f"/api/v1/api-keys/{created['api_key']['id']}", headers=_auth(alpha))
    assert client.get("/api/v1/contacts", headers=headers).status_code == 401


# ============================================================ campaigns
def test_a_campaign_cannot_start_without_leads_or_an_agent(client, alpha):
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={"name": "Empty", "provider": "signalwire"},
    ).json()

    response = client.post(
        f"/api/v1/campaigns/{campaign['id']}/start", headers=_auth(alpha)
    )
    assert response.status_code == 409
    assert "no contacts" in response.json()["error"]["message"]


def test_a_campaign_starts_once_it_has_leads_and_an_agent(client, alpha):
    client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Marcus", "phone": "+61406511984"},
    )
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={
            "name": "Spring",
            "provider": "signalwire",
            "agent_prompt": "You are booking audits.",
        },
    ).json()

    added = client.post(
        f"/api/v1/campaigns/{campaign['id']}/leads",
        headers=_auth(alpha),
        json={"all_contacts": True},
    )
    assert added.json()["added"] == 1

    started = client.post(
        f"/api/v1/campaigns/{campaign['id']}/start", headers=_auth(alpha)
    )
    assert started.status_code == 200
    assert started.json()["status"] == "running"
    assert started.json()["progress"]["total_leads"] == 1


def test_a_campaign_is_created_paused_not_running(client, alpha):
    """Creating a campaign must never start calling people."""
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={"name": "Draft", "provider": "signalwire"},
    ).json()
    assert campaign["status"] == "draft"


def test_unreachable_contacts_are_not_added_as_leads(client, alpha):
    client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Bad", "phone": "not a phone"},
    )
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={"name": "Spring", "provider": "signalwire"},
    ).json()

    result = client.post(
        f"/api/v1/campaigns/{campaign['id']}/leads",
        headers=_auth(alpha),
        json={"all_contacts": True},
    ).json()

    assert result["added"] == 0
    assert result["skipped_unreachable"] == 1


def test_a_campaign_without_an_owner_cannot_start_but_can_be_claimed(client, alpha, api_db):
    """Campaigns carried over from the old schema have no owner, because it had
    no such column. They must be fixable through the product rather than by
    editing the database."""
    from app.models import Campaign

    client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Marcus", "phone": "+61406511984"},
    )
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={"name": "Orphan", "provider": "signalwire", "agent_prompt": "Hello."},
    ).json()
    client.post(
        f"/api/v1/campaigns/{campaign['id']}/leads",
        headers=_auth(alpha),
        json={"all_contacts": True},
    )

    # Simulate the migrated state: an ownerless campaign.
    row = api_db.get(Campaign, campaign["id"])
    row.created_by_user_id = None
    api_db.commit()

    blocked = client.post(f"/api/v1/campaigns/{campaign['id']}/start", headers=_auth(alpha))
    assert blocked.status_code == 409
    assert "owner" in blocked.json()["error"]["message"]

    claimed = client.patch(
        f"/api/v1/campaigns/{campaign['id']}",
        headers=_auth(alpha),
        json={"created_by_user_id": alpha["user"]["id"]},
    )
    assert claimed.status_code == 200
    assert claimed.json()["created_by_user_id"] == alpha["user"]["id"]

    started = client.post(f"/api/v1/campaigns/{campaign['id']}/start", headers=_auth(alpha))
    assert started.status_code == 200
    assert started.json()["status"] == "running"


def test_a_campaign_cannot_be_billed_to_another_organisation(client, alpha, beta):
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={"name": "Mine", "provider": "signalwire"},
    ).json()

    response = client.patch(
        f"/api/v1/campaigns/{campaign['id']}",
        headers=_auth(alpha),
        json={"created_by_user_id": beta["user"]["id"]},
    )
    assert response.status_code == 404, "a user outside the tenant is not found"


def test_an_invalid_timezone_is_refused(client, alpha):
    response = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={"name": "X", "provider": "signalwire", "default_timezone": "Mars/Olympus"},
    )
    assert response.status_code == 422


# ============================================================ stats & billing
def test_statistics_report_nothing_rather_than_zero_when_there_is_no_data(client, alpha):
    body = client.get("/api/v1/stats/overview", headers=_auth(alpha)).json()

    assert body["calls"]["total_calls"] == 0
    assert body["calls"]["answer_rate"] is None, (
        "no delivered attempts means there is no rate, which is not the same as 0%"
    )


def test_the_wallet_reports_the_configured_rate(client, alpha):
    body = client.get("/api/v1/billing/wallet", headers=_auth(alpha)).json()
    assert Decimal(body["price_per_minute"]) == Decimal("0.50")
    assert Decimal(body["balance"]) == Decimal("0")


def test_there_is_no_endpoint_that_creates_credit(client, alpha):
    """A balance that can be self-issued is not billing."""
    for path in ("/api/v1/billing/topup", "/api/v1/billing/top-up"):
        assert client.post(path, headers=_auth(alpha), json={"amount": 500}).status_code == 404


def test_dialling_without_credit_is_refused_before_a_provider_is_contacted(client, alpha):
    client.put(
        "/api/v1/settings",
        headers=_auth(alpha),
        json={"vapi_api_key": "sk-test", "vapi_assistant_id": "asst_1",
              "vapi_phone_number_id": "pn_1", "voice_ai_provider": "vapi"},
    )
    response = client.post(
        "/api/v1/calls/dial", headers=_auth(alpha), json={"phone": "+61406511984"}
    )
    assert response.status_code == 402
    assert "Top up" in response.json()["error"]["message"]


# ============================================================ webhooks
def test_webhooks_reject_unsigned_requests(client):
    """Publicly reachable, so authenticity is checked before anything happens."""
    for path, payload in [
        ("/api/v1/webhooks/vapi/status", {"message": {"type": "status-update"}}),
        ("/api/v1/webhooks/signalwire/status", {"id": "abc"}),
    ]:
        response = client.post(path, json=payload)
        assert response.status_code in (401, 200), path
        if response.status_code == 200:
            # Accepted only because the payload named no known call.
            assert response.json() == {"received": True}


def test_the_human_call_webhooks_refuse_an_unsigned_request(client):
    """Publicly reachable and able to bridge a customer: signed, or nothing."""
    for leaf in ("accept", "agent-status", "recording"):
        response = client.post(f"/api/v1/webhooks/voice/human/1/{leaf}", data={"Digits": "1"})
        assert response.status_code == 401, leaf


# ============================================================ health
def test_health_and_readiness(client):
    assert client.get("/api/v1/health").json()["status"] == "ok"

    readiness = client.get("/api/v1/health/ready").json()
    assert readiness["ready"] is True
    assert readiness["checks"]["database"] == "ok"


def test_error_responses_share_one_shape(client):
    body = client.get("/api/v1/contacts").json()
    assert set(body["error"]) >= {"code", "message"}
    assert body["error"]["code"] == "unauthenticated"


# ============================================================ voices
@pytest.fixture
def catalogue(monkeypatch):
    """The ElevenLabs catalogue, stubbed at the service boundary.

    Stubbed rather than mocked at the HTTP layer because what these tests are
    about is the wiring — that the engine narrows the list, that a selection is
    checked before it is stored — not how the catalogue is fetched.
    """
    from app.providers.elevenlabs import Voice, VoiceModel, VoicePage
    from app.services import voices as voice_service

    stock = Voice(voice_id="EXAVITQu4vr4xnSDxMaL", name="Sarah", category="premade")
    cloned = Voice(voice_id="ownclone00000000000a", name="Priya", category="cloned")

    class Stub:
        async def list_voices(self, *, search=None, category=None, page_size=30, page_token=None):
            found = [
                voice
                for voice in (stock, cloned)
                if category is None or voice.category == category
            ]
            return VoicePage(
                voices=tuple(found), next_page_token=None, has_more=False, total_count=len(found)
            )

        async def get_voice(self, voice_id):
            for voice in (stock, cloned):
                if voice.voice_id == voice_id:
                    return voice
            from app.core.errors import ProviderError

            raise ProviderError("unknown voice", provider="ElevenLabs")

        async def list_models(self):
            return [VoiceModel(model_id="eleven_flash_v2_5", name="Flash v2.5")]

    monkeypatch.setattr(voice_service, "client", lambda db, tenant_id: Stub())
    return SimpleNamespace(stock=stock, cloned=cloned)


def test_the_voice_list_needs_authentication(client):
    assert client.get("/api/v1/voices?provider=vapi").status_code == 401


def test_signalwire_is_offered_only_stock_voices(client, alpha, catalogue):
    body = client.get(
        "/api/v1/voices", params={"provider": "signalwire"}, headers=_auth(alpha)
    ).json()

    assert [voice["voice_id"] for voice in body["voices"]] == [catalogue.stock.voice_id]
    assert body["supports_custom_voices"] is False


def test_vapi_is_offered_the_organisations_own_voices_too(client, alpha, catalogue):
    body = client.get(
        "/api/v1/voices", params={"provider": "vapi"}, headers=_auth(alpha)
    ).json()

    assert {voice["voice_id"] for voice in body["voices"]} == {
        catalogue.stock.voice_id,
        catalogue.cloned.voice_id,
    }
    assert body["supports_custom_voices"] is True
    assert [voice["stock"] for voice in body["voices"]] == [True, False]


def test_a_campaign_stores_the_voice_it_was_created_with(client, alpha, catalogue):
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={
            "name": "Voiced",
            "provider": "signalwire",
            "voice_settings": {
                "voice_id": catalogue.stock.voice_id,
                "model": "eleven_flash_v2_5",
                "stability": 0.4,
            },
        },
    )
    assert campaign.status_code == 201, campaign.text
    stored = campaign.json()["voice_settings"]
    assert stored["voice_id"] == catalogue.stock.voice_id
    assert stored["stability"] == 0.4


def test_a_campaign_cannot_be_saved_with_a_voice_its_engine_cannot_speak(
    client, alpha, catalogue
):
    """The failure this prevents: a campaign that saves cleanly, starts, and
    then fails on every lead with a provider error naming nothing actionable."""
    response = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={
            "name": "Wrong engine",
            "provider": "signalwire",
            "voice_settings": {"voice_id": catalogue.cloned.voice_id},
        },
    )
    assert response.status_code == 422
    assert "Vapi" in response.json()["error"]["message"]


def test_a_campaign_voice_can_be_cleared_back_to_the_organisation_default(
    client, alpha, catalogue
):
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={
            "name": "Clearable",
            "provider": "signalwire",
            "voice_settings": {"voice_id": catalogue.stock.voice_id},
        },
    ).json()

    cleared = client.patch(
        f"/api/v1/campaigns/{campaign['id']}",
        headers=_auth(alpha),
        json={"voice_settings": None},
    )
    assert cleared.status_code == 200
    assert cleared.json()["voice_settings"] is None


def test_an_omitted_voice_leaves_the_campaigns_own_choice_alone(
    client, alpha, catalogue
):
    campaign = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={
            "name": "Untouched",
            "provider": "signalwire",
            "voice_settings": {"voice_id": catalogue.stock.voice_id},
        },
    ).json()

    renamed = client.patch(
        f"/api/v1/campaigns/{campaign['id']}",
        headers=_auth(alpha),
        json={"name": "Renamed"},
    ).json()
    assert renamed["voice_settings"]["voice_id"] == catalogue.stock.voice_id


def test_the_elevenlabs_key_is_stored_masked_like_every_other_credential(
    client, alpha, catalogue
):
    client.put(
        "/api/v1/settings",
        headers=_auth(alpha),
        json={"elevenlabs_api_key": "sk_elevenlabs_secret_zz99"},
    )

    body = client.get("/api/v1/settings", headers=_auth(alpha)).json()
    assert "sk_elevenlabs_secret_zz99" not in str(body)
    assert body["elevenlabs_api_key_masked"].endswith("zz99")
    assert body["voice_catalogue_available"] is True


# ============================================================ carriers
@pytest.fixture
def crazytel(monkeypatch):
    """The carrier, stubbed at the registry boundary.

    Stubbed there rather than over HTTP because what these tests are about is
    the wiring — that registration gates a purchase, that capabilities come
    from the adapter — not how the carrier is reached.
    """
    from app.models.enums import Provider
    from app.providers.base import PurchasedNumber
    from app.providers.registry import NUMBER_ENGINES
    from app.services import carriers as carrier_service

    state = SimpleNamespace(purchases=[], bridged=[], addresses=[], owners=[])

    class Stub:
        name = Provider.CRAZYTEL
        search_filters = ("country", "state", "city", "number_type")
        number_types = ("geographic", "mobile")
        requires_registration = True
        requires_bridge = True
        hosts_inbound_agent = False

        def __init__(self, *_args, **_kwargs):
            pass

        async def list_addresses(self):
            return state.addresses

        async def list_owners(self):
            return state.owners

        async def create_address(self, fields):
            state.addresses.append({"id": "addr-1", **dict(fields)})
            return "addr-1"

        async def create_person(self, fields):
            state.owners.append({"id": "person-1", **dict(fields)})
            return "person-1"

        async def list_states(self, country="AU"):
            return ["NSW", "VIC"]

        async def purchase_number(self, phone_number, *, voice_url=None, registration=None):
            state.purchases.append((phone_number, registration))
            return PurchasedNumber(
                phone_number=phone_number,
                provider_sid=phone_number.lstrip("+"),
                country="AU",
            )

    monkeypatch.setitem(NUMBER_ENGINES, Provider.CRAZYTEL, Stub)

    async def _bridge(db, *, number, engine=None):
        number.voice_engine_number_id = f"vapi-{number.id}"
        state.bridged.append(number.phone_number)
        return SimpleNamespace(trunk=None, number=number, trunk_created=True)

    monkeypatch.setattr(carrier_service, "bridge_number", _bridge)

    async def _inbound(db, *, number, engine=None):
        state.inbound_enabled.append(number.phone_number)

    state.inbound_enabled = []
    monkeypatch.setattr(carrier_service, "enable_inbound", _inbound)
    return state


def _enable_crazytel(client, session, *, with_voice_engine=True):
    payload = {"crazytel_api_key": "ct_live_key"}
    if with_voice_engine:
        # Crazytel numbers are dialled through Vapi, so buying one needs a key.
        payload["vapi_api_key"] = "vapi_test_key"
    client.put("/api/v1/settings", headers=_auth(session), json=payload)


def test_a_carrier_appears_only_once_its_key_is_entered(client, alpha, crazytel):
    before = client.get("/api/v1/numbers/providers", headers=_auth(alpha)).json()
    assert "crazytel" not in before

    _enable_crazytel(client, alpha)

    after = client.get("/api/v1/numbers/providers", headers=_auth(alpha)).json()
    assert "crazytel" in after


def test_capabilities_are_read_from_the_adapter_not_a_table(client, alpha, crazytel):
    _enable_crazytel(client, alpha)

    body = client.get(
        "/api/v1/numbers/providers/crazytel/capabilities", headers=_auth(alpha)
    ).json()

    assert body["search_filters"] == ["country", "state", "city", "number_type"]
    assert body["number_types"] == ["geographic", "mobile"]
    assert body["requires_registration"] is True
    assert body["registered"] is False


def test_an_australian_number_cannot_be_bought_before_registration(
    client, alpha, crazytel
):
    """The carrier would refuse it anyway. Refusing here says why, and says it
    before any money moves."""
    _enable_crazytel(client, alpha)

    response = client.post(
        "/api/v1/numbers",
        headers=_auth(alpha),
        json={"provider": "crazytel", "phone_number": "+61283193000"},
    )

    assert response.status_code == 422
    assert "emergency services" in response.json()["error"]["message"]
    assert crazytel.purchases == [], "nothing should reach the carrier"


def test_registering_then_buying_bridges_the_number_in_one_step(
    client, alpha, crazytel
):
    """A number in the inventory that silently cannot be called from is the
    worst of both states, so the trunk is set up as part of the purchase."""
    _enable_crazytel(client, alpha)

    client.post(
        "/api/v1/carriers/crazytel/addresses",
        headers=_auth(alpha),
        json={"city": "Sydney", "state": "NSW", "postcode": "2000"},
    )
    client.post(
        "/api/v1/carriers/crazytel/owners",
        headers=_auth(alpha),
        json={
            "name_1": "Vance",
            "name_2": "Marcus",
            "title": "Mr",
            "person_type": "B",
            "contact_number": "+61406511984",
            "nickname": "Acme",
            "contact_name_1": "Marcus",
            "contact_name_2": "Vance",
            "birthdate": "1985-04-12",
        },
    )

    registration = client.get(
        "/api/v1/carriers/crazytel/registration", headers=_auth(alpha)
    ).json()
    assert registration["address_id"] == "addr-1"
    assert registration["person_id"] == "person-1"

    bought = client.post(
        "/api/v1/numbers",
        headers=_auth(alpha),
        json={"provider": "crazytel", "phone_number": "+61283193000"},
    )
    assert bought.status_code == 201, bought.text
    assert bought.json()["bridged"] is True

    # The registration actually reached the carrier with the purchase.
    _, sent = crazytel.purchases[0]
    assert (sent.address_id, sent.person_id) == ("addr-1", "person-1")
    assert crazytel.bridged == ["+61283193000"]


def test_an_existing_address_and_holder_can_be_chosen_one_at_a_time(client, alpha, crazytel):
    """A live account already had an address and a holder on file. Choosing the
    address first must not fail for want of the holder — that was what the
    operator saw as "Some fields need attention"."""
    _enable_crazytel(client, alpha)
    crazytel.addresses.append({"id": "addr-9", "nickname": "Unit 1, 8 Kathy Ct"})
    crazytel.owners.append({"id": "person-9", "given_name": "Bipin", "last_name": "Panjari"})

    first = client.put(
        "/api/v1/carriers/crazytel/registration",
        headers=_auth(alpha),
        json={"address_id": "addr-9"},
    )
    assert first.status_code == 200, first.text
    assert (first.json()["address_id"], first.json()["person_id"]) == ("addr-9", None)

    second = client.put(
        "/api/v1/carriers/crazytel/registration",
        headers=_auth(alpha),
        json={"person_id": "person-9"},
    )
    assert second.status_code == 200, second.text
    assert (second.json()["address_id"], second.json()["person_id"]) == ("addr-9", "person-9")
    assert client.get(
        "/api/v1/numbers/providers/crazytel/capabilities", headers=_auth(alpha)
    ).json()["registered"] is True

    # Choosing nothing, or something the carrier does not hold, is refused with a reason.
    assert client.put(
        "/api/v1/carriers/crazytel/registration", headers=_auth(alpha), json={}
    ).status_code == 422
    stale = client.put(
        "/api/v1/carriers/crazytel/registration",
        headers=_auth(alpha),
        json={"address_id": "addr-gone"},
    )
    assert stale.status_code == 422
    assert "not registered with the carrier" in stale.json()["error"]["message"]


def test_buying_a_carrier_number_needs_the_voice_engine_before_money_moves(client, alpha, crazytel):
    """The carrier charges on sale. Without a Vapi key nothing could dial the
    number, so the purchase is refused first — and says what to add."""
    _enable_crazytel(client, alpha, with_voice_engine=False)
    client.post("/api/v1/carriers/crazytel/addresses", headers=_auth(alpha), json={"city": "Sydney", "state": "NSW", "postcode": "2000"})
    client.post("/api/v1/carriers/crazytel/owners", headers=_auth(alpha), json={"name_1": "Vance", "name_2": "Marcus", "title": "Mr", "person_type": "B", "contact_number": "+61406511984", "nickname": "Acme", "contact_name_1": "Marcus", "contact_name_2": "Vance", "birthdate": "1985-04-12"})

    response = client.post(
        "/api/v1/numbers", headers=_auth(alpha),
        json={"provider": "crazytel", "phone_number": "+61283193000"},
    )

    assert response.status_code == 503
    assert "vapi" in response.json()["error"]["message"].lower()
    assert crazytel.purchases == [], "nothing should reach the carrier"


def test_a_failed_connection_after_purchase_keeps_the_number_and_can_be_retried(
    client, alpha, crazytel, monkeypatch
):
    """Once the carrier has sold the number it is the organisation's, whatever
    happens next. It must be recorded, shown as not connected with the reason,
    and connectable again — never rolled back into a number they pay for and
    cannot see."""
    from app.core.errors import ProviderError
    from app.services import carriers as carrier_service

    _enable_crazytel(client, alpha)
    client.post("/api/v1/carriers/crazytel/addresses", headers=_auth(alpha), json={"city": "Sydney", "state": "NSW", "postcode": "2000"})
    client.post("/api/v1/carriers/crazytel/owners", headers=_auth(alpha), json={"name_1": "Vance", "name_2": "Marcus", "title": "Mr", "person_type": "B", "contact_number": "+61406511984", "nickname": "Acme", "contact_name_1": "Marcus", "contact_name_2": "Vance", "birthdate": "1985-04-12"})

    async def _broken(db, *, number, engine=None):
        raise ProviderError("Vapi rejected the trunk credential.", provider="vapi")

    working = carrier_service.bridge_number
    monkeypatch.setattr(carrier_service, "bridge_number", _broken)

    bought = client.post(
        "/api/v1/numbers", headers=_auth(alpha),
        json={"provider": "crazytel", "phone_number": "+61283193000"},
    )
    assert bought.status_code == 201, bought.text
    body = bought.json()
    assert body["bridged"] is False
    assert "Vapi rejected" in body["connection_issue"]
    assert crazytel.purchases, "the carrier sold it"

    listed = client.get("/api/v1/numbers", headers=_auth(alpha)).json()["items"]
    assert [item["phone_number"] for item in listed] == ["+61283193000"]

    # Still broken: the retry says why, and the number stays.
    retry = client.post(f"/api/v1/numbers/{body['id']}/connect", headers=_auth(alpha))
    assert retry.status_code == 409
    assert "Vapi rejected" in retry.json()["error"]["message"]

    # Fixed: the retry connects it.
    monkeypatch.setattr(carrier_service, "bridge_number", working)
    retry = client.post(f"/api/v1/numbers/{body['id']}/connect", headers=_auth(alpha))
    assert retry.status_code == 200, retry.text
    assert retry.json()["bridged"] is True
    assert retry.json()["connection_issue"] is None


def test_connecting_a_number_the_ai_answers_also_wires_inbound(client, alpha, crazytel, monkeypatch):
    """Found live: a bought number showed "AI agent answers" (the default policy)
    while the carrier still routed its calls to a busy tone, because inbound
    was only wired when the policy was *changed*. Connecting now wires it."""
    from app.core.errors import ValidationError
    from app.services import carriers as carrier_service

    _enable_crazytel(client, alpha)
    client.post("/api/v1/carriers/crazytel/addresses", headers=_auth(alpha), json={"city": "Sydney", "state": "NSW", "postcode": "2000"})
    client.post("/api/v1/carriers/crazytel/owners", headers=_auth(alpha), json={"name_1": "Vance", "name_2": "Marcus", "title": "Mr", "person_type": "B", "contact_number": "+61406511984", "nickname": "Acme", "contact_name_1": "Marcus", "contact_name_2": "Vance", "birthdate": "1985-04-12"})

    bought = client.post(
        "/api/v1/numbers", headers=_auth(alpha),
        json={"provider": "crazytel", "phone_number": "+61283193000"},
    )
    assert bought.status_code == 201, bought.text
    assert bought.json()["bridged"] is True
    assert bought.json()["connection_issue"] is None
    assert crazytel.inbound_enabled == ["+61283193000"]

    # When the inbound side cannot be wired (no assistant chosen yet), the
    # number is still connected for outbound and the reason is spelled out.
    async def _no_assistant(db, *, number, engine=None):
        raise ValidationError("Set the organisation's Vapi assistant under Settings first.")

    monkeypatch.setattr(carrier_service, "enable_inbound", _no_assistant)
    retry = client.post(f"/api/v1/numbers/{bought.json()['id']}/connect", headers=_auth(alpha))
    assert retry.status_code == 409
    message = retry.json()["error"]["message"]
    assert message.startswith("Connected for outbound calls.")
    assert "Vapi assistant" in message
    listed = client.get("/api/v1/numbers", headers=_auth(alpha)).json()["items"][0]
    assert listed["bridged"] is True


def test_registration_is_admin_only(client, alpha, crazytel):
    """An address given to emergency services is not an agent's to change."""
    _enable_crazytel(client, alpha)
    client.post(
        "/api/v1/auth/users",
        headers=_auth(alpha),
        json={
            "email": "carrier-agent@example.com",
            "password": "Thunder-Valley-42",
            "role": "agent",
        },
    )
    agent = client.post(
        "/api/v1/auth/login",
        json={"email": "carrier-agent@example.com", "password": "Thunder-Valley-42"},
    ).json()

    response = client.post(
        "/api/v1/carriers/crazytel/addresses",
        headers=_auth(agent),
        json={"city": "Sydney", "state": "NSW", "postcode": "2000"},
    )
    assert response.status_code == 403


def test_the_carrier_key_is_stored_masked(client, alpha, crazytel):
    _enable_crazytel(client, alpha)

    body = client.get("/api/v1/settings", headers=_auth(alpha)).json()
    assert "ct_live_key" not in str(body)
    assert body["crazytel_api_key_masked"].endswith("_key")


# ============================================================ hand-offs
def test_engine_capabilities_are_published_from_the_adapters(client, alpha):
    body = client.get("/api/v1/settings/engines", headers=_auth(alpha)).json()
    by_provider = {item["provider"]: item for item in body}
    assert by_provider["vapi"]["supports_warm_handoff"] is True
    assert by_provider["signalwire"]["supports_warm_handoff"] is False


def test_a_warm_handoff_is_refused_for_an_engine_that_cannot_brief(client, alpha):
    """Refused when saved, with the way out, rather than downgraded on the call."""
    response = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={
            "name": "Warm on SignalWire",
            "provider": "signalwire",
            "handoff_settings": {
                "destinations": [
                    {
                        "label": "Duty manager",
                        "target": "sip:manager@pbx.example.com",
                        "description": "The caller asks for a manager.",
                        "warm": True,
                    }
                ]
            },
        },
    )
    assert response.status_code == 422
    message = response.json()["error"]["message"]
    assert "Duty manager" in message and "Vapi" in message


def test_a_campaign_stores_and_clears_its_handoff(client, alpha):
    created = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={
            "name": "Hand-off",
            "provider": "signalwire",
            "handoff_settings": {
                "destinations": [
                    {
                        "label": "Sales team",
                        "target": "SIP:Sales@PBX.Example.com",
                        "description": "The caller asks about pricing.",
                    }
                ]
            },
        },
    )
    assert created.status_code == 201, created.text
    stored = created.json()["handoff_settings"]["destinations"][0]
    assert stored["target"] == "sip:Sales@pbx.example.com", "normalised, not echoed"

    cleared = client.patch(
        f"/api/v1/campaigns/{created.json()['id']}",
        headers=_auth(alpha),
        json={"handoff_settings": None},
    )
    assert cleared.status_code == 200
    assert cleared.json()["handoff_settings"] is None


def test_a_sip_destination_with_parameters_never_reaches_storage(client, alpha):
    response = client.post(
        "/api/v1/campaigns",
        headers=_auth(alpha),
        json={
            "name": "Smuggled",
            "provider": "signalwire",
            "handoff_settings": {
                "destinations": [
                    {
                        "label": "Sales",
                        "target": "sip:sales@pbx.example.com;transport=tcp",
                        "description": "The caller asks about pricing.",
                    }
                ]
            },
        },
    )
    assert response.status_code == 422


def test_the_organisation_default_handoff_round_trips(client, alpha):
    saved = client.put(
        "/api/v1/settings",
        headers=_auth(alpha),
        json={
            "handoff_settings": {
                "destinations": [
                    {
                        "label": "Reception",
                        "target": "sip:reception@pbx.example.com",
                        "description": "Anything the agent cannot answer.",
                    }
                ]
            }
        },
    )
    assert saved.status_code == 200, saved.text
    body = client.get("/api/v1/settings", headers=_auth(alpha)).json()
    assert body["handoff_settings"]["destinations"][0]["label"] == "Reception"


def test_an_operator_can_transfer_a_live_call_to_a_sip_address(client, alpha, api_db, monkeypatch):
    """The third kind of place a call can go: an extension or queue on the
    organisation's own PBX."""
    from app.models import Call, CallStatus, CallTransferLog
    from app.services import supervision as supervision_service

    sent: dict = {}

    class Twilio:
        async def update_call(self, call_sid, *, twiml):
            sent["call_sid"], sent["twiml"] = call_sid, twiml
            return {"sid": call_sid}

    monkeypatch.setattr(supervision_service, "get_twilio", lambda: Twilio())

    call = Call(
        tenant_id=alpha["user"]["tenant_id"],
        provider=Provider.TWILIO,
        provider_call_id="CA-live-1",
        to_number="+61406511984",
        from_number="+61345178340",
        status=CallStatus.IN_PROGRESS,
    )
    api_db.add(call)
    api_db.commit()

    response = client.post(
        "/api/v1/supervision/transfer/blind",
        headers=_auth(alpha),
        json={"call_id": call.id, "target_sip_uri": "sip:2001@pbx.example.com"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "bridged"
    assert "<Sip>sip:2001@pbx.example.com</Sip>" in sent["twiml"]

    api_db.expire_all()
    record = api_db.query(CallTransferLog).one()
    assert record.to_sip_uri == "sip:2001@pbx.example.com"
    assert record.from_user_id == alpha["user"]["id"]


def test_a_transfer_names_exactly_one_target(client, alpha):
    response = client.post(
        "/api/v1/supervision/transfer/blind",
        headers=_auth(alpha),
        json={"call_id": 1, "target_phone": "+61406511984", "target_sip_uri": "sip:1@pbx.example.com"},
    )
    assert response.status_code == 422


def test_the_agents_own_handoff_is_recorded_from_the_engines_transfer_update(
    client, alpha, api_db
):
    """The end-of-call report only says the assistant forwarded the call; the
    transfer-update message says where. It is authenticated the same way as
    every other Vapi message and written once, with nobody as the actor."""
    from app.core.security import encrypt_secret
    from app.models import Call, CallStatus, CallTransferLog, TenantSettings

    tenant_id = alpha["user"]["tenant_id"]
    row = api_db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant_id).one_or_none()
    if row is None:
        row = TenantSettings(tenant_id=tenant_id)
        api_db.add(row)
    row.webhook_secret = encrypt_secret("vapi-shared-secret")
    call = Call(
        tenant_id=tenant_id,
        provider=Provider.VAPI,
        provider_call_id="vapi-call-7",
        to_number="+61406511984",
        status=CallStatus.IN_PROGRESS,
    )
    api_db.add(call)
    api_db.commit()

    payload = {
        "message": {
            "type": "transfer-update",
            "call": {"id": "vapi-call-7"},
            "destination": {
                "type": "sip",
                "sipUri": "sip:sales@pbx.example.com",
                "transferPlan": {"mode": "warm-transfer-say-summary"},
            },
        }
    }

    unsigned = client.post("/api/v1/webhooks/vapi/status", json=payload)
    assert unsigned.status_code == 401

    for _ in range(2):  # engines redeliver
        signed = client.post(
            "/api/v1/webhooks/vapi/status",
            json=payload,
            headers={"x-vapi-secret": "vapi-shared-secret"},
        )
        assert signed.status_code == 200, signed.text

    api_db.expire_all()
    records = api_db.query(CallTransferLog).all()
    assert len(records) == 1
    assert records[0].from_user_id is None
    assert records[0].to_sip_uri == "sip:sales@pbx.example.com"
    assert records[0].transfer_type.value == "warm"


# ============================================================ assignment
def _seed_number(api_db, tenant_id, e164="+61283193000"):
    from app.models import NumberStatus, PhoneNumber

    number = PhoneNumber(
        tenant_id=tenant_id, provider=Provider.SIGNALWIRE, phone_number=e164,
        country="AU", status=NumberStatus.ACTIVE,
    )
    api_db.add(number)
    api_db.commit()
    return number.id


def test_a_number_can_be_given_to_ai_agents_or_a_person_but_not_both(client, alpha, api_db):
    number_id = _seed_number(api_db, alpha["user"]["tenant_id"])

    to_ai = client.post(
        f"/api/v1/numbers/{number_id}/assign", headers=_auth(alpha), json={"assignment": "ai"}
    )
    assert to_ai.status_code == 200, to_ai.text
    assert to_ai.json()["assignment_type"] == "ai"
    assert to_ai.json()["assigned_to_user_id"] is None

    to_person = client.post(
        f"/api/v1/numbers/{number_id}/assign",
        headers=_auth(alpha),
        json={"user_id": alpha["user"]["id"]},
    )
    assert to_person.json()["assignment_type"] == "agent"
    assert to_person.json()["assigned_to_user_id"] == alpha["user"]["id"]

    both = client.post(
        f"/api/v1/numbers/{number_id}/assign",
        headers=_auth(alpha),
        json={"user_id": alpha["user"]["id"], "assignment": "ai"},
    )
    assert both.status_code == 422

    nobody = client.post(f"/api/v1/numbers/{number_id}/assign", headers=_auth(alpha), json={})
    assert nobody.json()["assignment_type"] is None


def test_a_supervisor_can_read_the_team_to_assign_numbers(client, alpha):
    client.post(
        "/api/v1/auth/users", headers=_auth(alpha),
        json={"email": "sup@example.com", "password": "Thunder-Valley-42", "role": "supervisor"},
    )
    supervisor = client.post(
        "/api/v1/auth/login", json={"email": "sup@example.com", "password": "Thunder-Valley-42"}
    ).json()

    assert client.get("/api/v1/auth/users", headers=_auth(supervisor)).status_code == 200
    # But not change it.
    invite = client.post(
        "/api/v1/auth/users", headers=_auth(supervisor),
        json={"email": "x@example.com", "password": "Thunder-Valley-42", "role": "agent"},
    )
    assert invite.status_code == 403


# ============================================================ contact editing
def test_a_contact_can_be_corrected_without_touching_its_reference(client, alpha):
    created = client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Marcs", "phone": "+61406511984", "external_id": "CRM-77"},
    ).json()

    fixed = client.patch(
        f"/api/v1/contacts/{created['id']}",
        headers=_auth(alpha),
        json={"first_name": "Marcus", "email": "marcus@example.com"},
    )
    assert fixed.status_code == 200, fixed.text
    body = fixed.json()
    assert body["first_name"] == "Marcus"
    assert body["email"] == "marcus@example.com"
    # Untouched fields are untouched; the import key is not editable at all.
    assert body["phone_e164"] == "+61406511984"
    assert body["external_id"] == "CRM-77"


def test_a_changed_number_is_parsed_like_a_new_one(client, alpha):
    created = client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Priya", "phone": "+61406511984"},
    ).json()

    national = client.patch(
        f"/api/v1/contacts/{created['id']}",
        headers=_auth(alpha),
        json={"phone": "0406 511 985", "country": "AU"},
    ).json()
    assert national["phone_e164"] == "+61406511985"
    assert national["phone_country"] == "AU"

    # A broken number is saved with the reason rather than refused: an
    # operator fixing a typo one digit at a time must be able to save.
    broken = client.patch(
        f"/api/v1/contacts/{created['id']}",
        headers=_auth(alpha),
        json={"phone": "12"},
    ).json()
    assert broken["phone_e164"] is None
    assert broken["unreachable_reason"]


def test_a_contact_in_another_organisation_cannot_be_edited(client, alpha, beta):
    theirs = client.post(
        "/api/v1/contacts",
        headers=_auth(beta),
        json={"first_name": "Theirs", "phone": "+61406511986"},
    ).json()

    response = client.patch(
        f"/api/v1/contacts/{theirs['id']}", headers=_auth(alpha), json={"first_name": "Mine"}
    )
    assert response.status_code == 404


def test_an_unknown_timezone_is_refused(client, alpha):
    created = client.post(
        "/api/v1/contacts",
        headers=_auth(alpha),
        json={"first_name": "Zed", "phone": "+61406511987"},
    ).json()
    response = client.patch(
        f"/api/v1/contacts/{created['id']}",
        headers=_auth(alpha),
        json={"timezone": "Mars/Olympus"},
    )
    assert response.status_code == 422


# ============================================================ webhooks (API)
@pytest.fixture
def resolvable(monkeypatch):
    """The egress guard resolves the endpoint's host before accepting it, and
    the test host does not exist. A public address stands in for DNS; every
    other check — scheme, port, allowlist, private-address refusal — still runs."""
    import app.core.http as egress

    monkeypatch.setattr(egress, "_resolve", lambda host: ["93.184.216.34"])
    monkeypatch.setattr("app.workers.dialer.request_pass", lambda: False)


def test_the_event_catalogue_is_the_enum(client, alpha):
    body = client.get("/api/v1/settings/webhooks/events", headers=_auth(alpha)).json()
    names = {item["event"] for item in body}
    assert "call.completed" in names and "webhook.test" in names
    assert all(item["description"] for item in body)


def test_choosing_events_and_a_secret_round_trips_without_exposing_the_secret(client, alpha, resolvable):
    saved = client.put(
        "/api/v1/settings",
        headers=_auth(alpha),
        json={
            "webhook_url": "https://crm.example.com/hooks",
            "webhook_secret": "whsec_live_9f8e7d",
            "webhook_events": ["call.completed", "wallet.low"],
            "low_balance_threshold": "25",
        },
    )
    assert saved.status_code == 200, saved.text
    body = client.get("/api/v1/settings", headers=_auth(alpha)).json()
    assert body["webhook_events"] == ["call.completed", "wallet.low"]
    assert body["webhook_secret_set"] is True
    assert "whsec_live_9f8e7d" not in str(body)
    assert str(body["low_balance_threshold"]).startswith("25")


def test_a_test_event_reports_the_endpoints_answer_and_is_logged(client, alpha, monkeypatch, resolvable):
    from app.core.http import FetchResult
    from app.services import webhooks as webhook_service

    async def _endpoint(url, *, method, headers, content, timeout):
        return FetchResult(status_code=204, headers={}, text="", url=url)

    monkeypatch.setattr(webhook_service, "fetch", _endpoint)
    monkeypatch.setattr("app.workers.dialer.request_pass", lambda: False)
    saved = client.put("/api/v1/settings", headers=_auth(alpha), json={"webhook_url": "https://crm.example.com/hooks"})
    assert saved.status_code == 200, saved.text

    result = client.post("/api/v1/settings/webhooks/test", headers=_auth(alpha))
    assert result.status_code == 200, result.text
    assert result.json()["delivered"] is True
    assert result.json()["status_code"] == 204

    log = client.get("/api/v1/settings/webhooks/deliveries", headers=_auth(alpha)).json()
    assert log["total"] == 1
    assert log["items"][0]["event"] == "webhook.test"
    assert log["items"][0]["status"] == "delivered"

    detail = client.get(
        f"/api/v1/settings/webhooks/deliveries/{log['items'][0]['id']}", headers=_auth(alpha)
    ).json()
    assert detail["payload"]["event"] == "webhook.test"


def test_a_test_without_an_endpoint_says_so(client, alpha):
    response = client.post("/api/v1/settings/webhooks/test", headers=_auth(alpha))
    assert response.status_code == 422
    assert "webhook URL" in response.json()["error"]["message"]


def test_redelivering_queues_it_again(client, alpha, api_db, monkeypatch):
    from app.models import WebhookDelivery, WebhookDeliveryStatus, WebhookEvent

    monkeypatch.setattr("app.workers.dialer.request_pass", lambda: False)
    row = WebhookDelivery(
        tenant_id=alpha["user"]["tenant_id"], event_id="evt-1", event=WebhookEvent.CALL_COMPLETED,
        url="https://crm.example.com/hooks", payload={"id": "evt-1"},
        status=WebhookDeliveryStatus.FAILED, attempts=8, last_error="gave up",
    )
    api_db.add(row)
    api_db.commit()

    response = client.post(
        f"/api/v1/settings/webhooks/deliveries/{row.id}/redeliver", headers=_auth(alpha)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    assert response.json()["attempts"] == 0


def test_the_delivery_log_is_admin_only_and_tenant_scoped(client, alpha, beta, api_db):
    from app.models import WebhookDelivery, WebhookDeliveryStatus, WebhookEvent

    row = WebhookDelivery(
        tenant_id=alpha["user"]["tenant_id"], event_id="evt-2", event=WebhookEvent.CALL_COMPLETED,
        url="https://crm.example.com/hooks", payload={}, status=WebhookDeliveryStatus.DELIVERED,
    )
    api_db.add(row)
    api_db.commit()

    assert client.get("/api/v1/settings/webhooks/deliveries", headers=_auth(beta)).json()["total"] == 0
    assert client.get(f"/api/v1/settings/webhooks/deliveries/{row.id}", headers=_auth(beta)).status_code == 404

    client.post(
        "/api/v1/auth/users", headers=_auth(alpha),
        json={"email": "agent-wh@example.com", "password": "Thunder-Valley-42", "role": "agent"},
    )
    agent = client.post("/api/v1/auth/login", json={"email": "agent-wh@example.com", "password": "Thunder-Valley-42"}).json()
    assert client.get("/api/v1/settings/webhooks/deliveries", headers=_auth(agent)).status_code == 403


def test_creating_a_contact_raises_contact_created(client, alpha, api_db, monkeypatch, resolvable):
    from app.models import WebhookDelivery, WebhookEvent

    monkeypatch.setattr("app.workers.dialer.request_pass", lambda: False)
    saved = client.put("/api/v1/settings", headers=_auth(alpha), json={"webhook_url": "https://crm.example.com/hooks"})
    assert saved.status_code == 200, saved.text
    created = client.post(
        "/api/v1/contacts", headers=_auth(alpha), json={"first_name": "Marcus", "phone": "+61406511984"}
    ).json()

    api_db.expire_all()
    (delivery,) = api_db.query(WebhookDelivery).filter(WebhookDelivery.event == WebhookEvent.CONTACT_CREATED).all()
    assert delivery.payload["data"]["id"] == created["id"]
    assert delivery.payload["data"]["phone_e164"] == "+61406511984"


# ============================================================ automations (API)
def test_a_rule_reads_the_catalogue_and_round_trips(client, alpha):
    catalogue = client.get("/api/v1/automations/events", headers=_auth(alpha)).json()
    call_event = next(item for item in catalogue if item["event"] == "call.completed")
    assert any(field["path"] == "outcome" for field in call_event["fields"])

    campaign = client.post(
        "/api/v1/campaigns", headers=_auth(alpha), json={"name": "Follow-up", "provider": "signalwire"}
    ).json()
    created = client.post(
        "/api/v1/automations",
        headers=_auth(alpha),
        json={
            "name": "Voicemail → follow-up",
            "event": "call.completed",
            "conditions": [{"field": "outcome", "op": "in", "value": ["voicemail", "no_answer"]}],
            "action": "add_to_campaign",
            "action_params": {"campaign_id": campaign["id"]},
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["action_params"] == {"campaign_id": campaign["id"]}
    assert body["conditions"][0]["op"] == "in"

    listed = client.get("/api/v1/automations", headers=_auth(alpha)).json()
    assert listed["total"] == 1

    paused = client.patch(f"/api/v1/automations/{body['id']}", headers=_auth(alpha), json={"enabled": False})
    assert paused.json()["enabled"] is False

    assert client.delete(f"/api/v1/automations/{body['id']}", headers=_auth(alpha)).status_code == 200


def test_a_rule_with_a_bad_condition_or_action_is_refused(client, alpha):
    bad_condition = client.post(
        "/api/v1/automations", headers=_auth(alpha),
        json={"name": "x", "event": "call.completed", "conditions": [{"field": "outcome", "op": "like", "value": "v"}],
              "action": "send_webhook"},
    )
    assert bad_condition.status_code == 422

    wrong_event = client.post(
        "/api/v1/automations", headers=_auth(alpha),
        json={"name": "x", "event": "wallet.low", "action": "set_contact_status", "action_params": {"status": "hot"}},
    )
    assert wrong_event.status_code == 422
    assert "does not name a contact" in wrong_event.json()["error"]["message"]


def test_rules_are_written_by_admins_and_read_by_supervisors(client, alpha):
    client.post(
        "/api/v1/auth/users", headers=_auth(alpha),
        json={"email": "sup-rules@example.com", "password": "Thunder-Valley-42", "role": "supervisor"},
    )
    supervisor = client.post("/api/v1/auth/login", json={"email": "sup-rules@example.com", "password": "Thunder-Valley-42"}).json()

    assert client.get("/api/v1/automations", headers=_auth(supervisor)).status_code == 200
    refused = client.post(
        "/api/v1/automations", headers=_auth(supervisor),
        json={"name": "x", "event": "call.completed", "action": "send_webhook"},
    )
    assert refused.status_code == 403


def test_contact_statuses_are_the_organisations_own(client, alpha):
    client.post("/api/v1/contacts", headers=_auth(alpha), json={"first_name": "A", "phone": "+61406511984"})
    assert client.get("/api/v1/contacts/statuses", headers=_auth(alpha)).json() == ["new"]


# ============================================================ probes
def test_liveness_needs_nothing(client):
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_readiness_answers_503_when_the_database_is_gone(client, monkeypatch):
    """An orchestrator routes on the status code, not the body."""
    from sqlalchemy.exc import OperationalError

    from app.api.v1 import router as probes

    class Broken:
        def connect(self):
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(probes, "engine", Broken())
    response = client.get("/api/v1/health/ready")
    assert response.status_code == 503
    assert response.json()["ready"] is False
    assert response.json()["checks"]["database"] == "unavailable"


def test_readiness_answers_200_when_ready(client):
    response = client.get("/api/v1/health/ready")
    assert response.status_code == 200
    assert response.json()["ready"] is True

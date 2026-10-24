"""Crazytel: the carrier, and the bridge that makes its numbers dialable.

Crazytel sells the number and the transport but places no calls — it has no
origination endpoint at all — so a Crazytel DID is inert until a voice engine
has been taught to dial through its SIP trunk. Almost everything worth testing
here is about that gap being closed, and about the two things the carrier
demands that no other carrier in this platform does: an emergency-services
registration before purchase, and a verified caller ID before a trunk can
exist — which a number bought on the account is, automatically.
"""
from __future__ import annotations

from typing import Any, Optional

import pytest
from sqlalchemy import select

from app.core.errors import ProviderError, ValidationError
from app.core.security import decrypt_secret, encrypt_secret
from app.models import (
    CarrierTrunk,
    NumberStatus,
    PhoneNumber,
    Provider,
    Role,
    TenantSettings,
)
from app.providers.base import NumberRegistration, NumberSearch, ProviderCredentials
from app.providers.crazytel import CrazytelProvider, generate_trunk_password
from app.services import carriers as carrier_service

REGISTRATION = NumberRegistration(address_id="addr-1", person_id="person-1")

AVAILABLE = {
    "did_number": "61283193000",
    "country": "AU",
    "number_type": "geographic",
    "state": "NSW",
    "city": "Sydney",
    "setup_fee": 0.0,
    "monthly_fee": 4.95,
    "max_channels": 10,
}
MOBILE = {
    "did_number": "61480032000",
    "country": "AU",
    "number_type": "mobile",
    "state": None,
    "city": None,
    "setup_fee": 0.0,
    "monthly_fee": 9.95,
    "max_channels": 5,
}


class FakeCarrier(CrazytelProvider):
    """The real adapter with only its transport replaced.

    Subclassed rather than reimplemented so every test exercises the actual
    request building, parsing and validation — a hand-written double would only
    prove the double behaves.
    """

    def __init__(self, routes: dict[tuple[str, str], Any], **kwargs):
        super().__init__(ProviderCredentials(api_key="ct_test", tenant_owned=True), **kwargs)
        self.routes = routes
        self.calls: list[tuple[str, str, dict]] = []

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append((method, path, kwargs))
        try:
            handler = self.routes[(method, path)]
        except KeyError:  # pragma: no cover - a test asked for an unstubbed route
            raise AssertionError(f"unstubbed route: {method} {path}")
        return handler(**kwargs) if callable(handler) else handler


# ================================================================== searching
@pytest.mark.asyncio
async def test_inventory_is_searched_by_state_and_type_not_area_code():
    """Australian numbering is not addressed by area code, so the query object
    carries what this carrier actually understands."""
    carrier = FakeCarrier({("GET", "/v1/phone-numbers/available-numbers/"): [AVAILABLE]})

    found = await carrier.search_numbers(
        NumberSearch(country="AU", state="NSW", city="Sydney", number_type="geographic")
    )

    _, _, kwargs = carrier.calls[0]
    assert kwargs["params"] == {
        "country": "AU",
        "state": "NSW",
        "city": "Sydney",
        "number_type": "geographic",
    }
    assert found[0].phone_number == "+61283193000"
    assert found[0].region == "NSW"
    assert found[0].monthly_cost == 4.95
    # Carrier facts survive rather than being flattened away: an AU mobile is
    # answered at a very different rate from a landline, and that is the whole
    # reason for buying one.
    assert found[0].capabilities["number_type"] == "geographic"


@pytest.mark.asyncio
async def test_an_area_code_is_not_smuggled_into_the_query():
    """A filter this carrier cannot honour must be dropped, not translated into
    a state it might not mean."""
    carrier = FakeCarrier({("GET", "/v1/phone-numbers/available-numbers/"): [AVAILABLE]})

    await carrier.search_numbers(NumberSearch(country="AU", area_code="02"))

    _, _, kwargs = carrier.calls[0]
    assert kwargs["params"] == {"country": "AU"}


@pytest.mark.asyncio
async def test_a_country_the_carrier_does_not_sell_is_refused_before_the_request():
    carrier = FakeCarrier({})
    with pytest.raises(ValidationError, match="AU and NZ"):
        await carrier.search_numbers(NumberSearch(country="US"))
    assert carrier.calls == []


@pytest.mark.asyncio
async def test_the_carriers_ten_result_cap_is_not_presented_as_the_whole_market():
    carrier = FakeCarrier(
        {("GET", "/v1/phone-numbers/available-numbers/"): [AVAILABLE, MOBILE]}
    )
    found = await carrier.search_numbers(NumberSearch(country="AU", limit=1))
    assert len(found) == 1


# ================================================================ purchasing
@pytest.mark.asyncio
async def test_a_purchase_without_registration_is_refused_before_money_moves():
    """The carrier would reject it anyway; refusing here says why, and says it
    before anything has been spent."""
    carrier = FakeCarrier({})

    with pytest.raises(ValidationError, match="registered service address"):
        await carrier.purchase_number("+61283193000")
    assert carrier.calls == [], "nothing should reach the carrier"


@pytest.mark.asyncio
async def test_a_purchase_sends_the_registration_and_parks_the_number():
    carrier = FakeCarrier(
        {
            ("POST", "/v1/phone-numbers/purchase"): {"message": "ok"},
            ("GET", "/v1/phone-numbers"): [AVAILABLE | {"primary_route": "congestion"}],
        }
    )

    bought = await carrier.purchase_number("+61283193000", registration=REGISTRATION)

    body = carrier.calls[0][2]["json"]
    assert body["address_id"] == "addr-1"
    assert body["person_id"] == "person-1"
    # Parked, not answering: this platform dials out, and a number that answers
    # into nothing is worse than one plainly not yet in service.
    assert body["primary_route"] == "congestion"
    # Recorded from what the carrier says it owns, not from what we asked for.
    assert bought.phone_number == "+61283193000"
    assert bought.provider_sid == "61283193000"


@pytest.mark.asyncio
async def test_a_purchase_the_carrier_does_not_then_list_is_reported_not_assumed():
    carrier = FakeCarrier(
        {
            ("POST", "/v1/phone-numbers/purchase"): {"message": "ok"},
            ("GET", "/v1/phone-numbers"): [],
        }
    )

    with pytest.raises(ProviderError, match="does not list the number as owned"):
        await carrier.purchase_number("+61283193000", registration=REGISTRATION)


# ============================================================== attestation
@pytest.mark.asyncio
async def test_attestation_is_none_rather_than_invented():
    """Australia does not run STIR/SHAKEN the way North America does. None is
    the honest answer; the platform then records it as unknown."""
    carrier = FakeCarrier({})
    assert await carrier.fetch_attestation("+61283193000") is None


# ================================================================== trunks
@pytest.mark.asyncio
async def test_a_caller_id_the_carrier_declines_says_where_to_verify_it():
    """Found live: the verified-caller-ID listing does not include DIDs bought
    on the account, yet the carrier's own rule is that a purchased number is
    verified. So the carrier decides, not a pre-check here — and when it does
    decline, the failure names the portal rather than echoing the raw error,
    because their API has no endpoint for verification."""
    def declined(**_kwargs):
        raise ProviderError(
            "Crazytel rejected the request: Caller ID is not verified",
            provider="Crazytel",
            upstream='{"detail":"Caller ID is not verified"}',
        )

    carrier = FakeCarrier({("POST", "/v1/sip-trunks/"): declined})

    with pytest.raises(ValidationError, match="Crazytel portal"):
        await carrier.create_trunk(
            caller_id_number="+61406511984", description="test", password="Abcdef123456"
        )
    # No request was spent asking for the verified list first.
    assert [path for _, path, _ in carrier.calls] == ["/v1/sip-trunks/"]


@pytest.mark.asyncio
async def test_a_bought_number_creates_a_trunk_without_a_verified_list_check():
    carrier = FakeCarrier(
        {
            ("POST", "/v1/sip-trunks/"): {
                "id": "trunk-uuid",
                "username": "CT123456",
                "sip_domain": "sip.crazytel.net",
                "enabled": True,
                "caller_id_number": "61283193000",
            },
        }
    )

    trunk = await carrier.create_trunk(
        caller_id_number="+61283193000", description="Platform", password="Abcdef123456"
    )

    assert trunk.trunk_id == "trunk-uuid"
    assert trunk.username == "CT123456"
    assert trunk.host == "sip.crazytel.net"


def test_a_generated_trunk_password_meets_the_carriers_stated_rule():
    """Composed to satisfy the rule rather than retried until it happens to."""
    for _ in range(50):
        password = generate_trunk_password()
        assert len(password) >= 8
        assert any(character.isupper() for character in password)
        assert any(character.islower() for character in password)
        assert any(character.isdigit() for character in password)


# ================================================================== the bridge
@pytest.fixture
def world(db, tenant_factory, user_factory):
    tenant = tenant_factory()
    user_factory(tenant, Role.ADMIN)
    db.add(
        TenantSettings(
            tenant_id=tenant.id,
            crazytel_api_key=encrypt_secret("ct_key"),
            crazytel_address_id="addr-1",
            crazytel_person_id="person-1",
        )
    )
    number = PhoneNumber(
        tenant_id=tenant.id,
        provider=Provider.CRAZYTEL,
        provider_sid="61283193000",
        phone_number="+61283193000",
        country="AU",
        status=NumberStatus.ACTIVE,
    )
    db.add(number)
    db.flush()
    return {"tenant": tenant, "number": number}


class StubVoice:
    """Stands in for Vapi's bring-your-own-trunk endpoints."""

    def __init__(self):
        self.registered_trunks: list[tuple] = []
        self.registered_numbers: list[tuple] = []
        self.released: list[str] = []

    async def register_trunk(self, trunk, *, secret):
        self.registered_trunks.append((trunk, secret))
        return "vapi-credential-1"

    async def register_number(self, phone_number, *, credential_id, name=None):
        self.registered_numbers.append((phone_number, credential_id))
        return f"vapi-number-{len(self.registered_numbers)}"

    async def unregister_number(self, number_id):
        self.released.append(number_id)
        return True

    # inbound wiring
    def __getattr__(self, name):
        raise AttributeError(name)

    async def enable_inbound(self, credential_id, *, outbound_host, inbound_ips):
        self.inbound = (credential_id, outbound_host, inbound_ips)

    async def set_number_assistant(self, number_id, assistant_id):
        self.assistant = (number_id, assistant_id)

    async def set_number_server(self, number_id, *, url, secret):
        self.server = (number_id, url, secret)

    @staticmethod
    def inbound_sip_destination(credential_id, phone_number):
        from app.providers.base import SipDestination

        return SipDestination(user=phone_number, host=f"{credential_id}.sip.vapi.ai", port=5060)


class StubCarrier:
    signalling_hosts = ()

    def __init__(self):
        self.created = 0
        self.routed = []

    async def route_to_uri(self, phone_number, *, destination):
        self.routed.append((phone_number, destination))
        return True

    async def create_trunk(self, *, caller_id_number, description, password):
        from app.providers.base import SipTrunk

        self.created += 1
        self.password = password
        return SipTrunk(
            trunk_id=f"trunk-{self.created}",
            username="CT123456",
            host="sip.crazytel.net",
            caller_id_number=caller_id_number,
            description=description,
        )


@pytest.fixture
def bridge(monkeypatch):
    voice, carrier = StubVoice(), StubCarrier()
    monkeypatch.setattr(
        carrier_service, "get_voice_provider", lambda db, tenant_id, engine: voice
    )
    monkeypatch.setattr(
        carrier_service, "get_number_provider", lambda db, tenant_id, provider: carrier
    )
    return voice, carrier


@pytest.mark.asyncio
async def test_a_bought_number_becomes_dialable(db, world, bridge):
    """The whole point: a Crazytel DID cannot be called from until the voice
    engine holds both the trunk credential and the number."""
    voice, _ = bridge
    number = world["number"]

    result = await carrier_service.bridge_number(db, number=number)

    assert result.trunk_created is True
    assert number.voice_engine_number_id == "vapi-number-1"
    assert number.trunk_id == result.trunk.id
    assert voice.registered_numbers == [("+61283193000", "vapi-credential-1")]


@pytest.mark.asyncio
async def test_the_trunk_secret_is_stored_encrypted_because_it_is_the_only_copy(
    db, world, bridge
):
    """The carrier accepts a trunk password on create and never returns it. If
    this row is wrong, the trunk can never be re-registered."""
    voice, carrier = bridge

    result = await carrier_service.bridge_number(db, number=world["number"])

    assert result.trunk.secret.startswith("enc:")
    assert decrypt_secret(result.trunk.secret) == carrier.password
    # And it is what was handed to the voice engine.
    assert voice.registered_trunks[0][1] == carrier.password


@pytest.mark.asyncio
async def test_a_second_number_reuses_the_one_trunk(db, world, bridge):
    """One trunk carries every number. Creating one per DID would multiply the
    carrier's charge and the secrets to look after, for nothing."""
    voice, carrier = bridge
    second = PhoneNumber(
        tenant_id=world["tenant"].id,
        provider=Provider.CRAZYTEL,
        provider_sid="61283193001",
        phone_number="+61283193001",
        country="AU",
        status=NumberStatus.ACTIVE,
    )
    db.add(second)
    db.flush()

    first = await carrier_service.bridge_number(db, number=world["number"])
    again = await carrier_service.bridge_number(db, number=second)

    assert carrier.created == 1
    assert again.trunk_created is False
    assert again.trunk.id == first.trunk.id
    # One credential at the engine, two numbers on it.
    assert len(voice.registered_trunks) == 1
    assert len(voice.registered_numbers) == 2
    assert db.query(CarrierTrunk).count() == 1


@pytest.mark.asyncio
async def test_bridging_twice_does_not_register_the_number_twice(db, world, bridge):
    """A second registration would leave an orphan at the engine that this
    platform has no record of and would never clean up."""
    voice, _ = bridge

    await carrier_service.bridge_number(db, number=world["number"])
    await carrier_service.bridge_number(db, number=world["number"])

    assert len(voice.registered_numbers) == 1


@pytest.mark.asyncio
async def test_releasing_detaches_the_number_from_the_voice_engine(db, world, bridge):
    voice, _ = bridge
    number = world["number"]
    await carrier_service.bridge_number(db, number=number)

    assert await carrier_service.unbridge_number(db, number=number) is True
    assert voice.released == ["vapi-number-1"]
    assert number.voice_engine_number_id is None


# ============================================================== registration
def test_registration_is_required_only_by_carriers_that_demand_it(db, world):
    """Asked of the adapter, never of a list of carrier names here."""
    assert (
        carrier_service.require_registration(db, world["tenant"].id, Provider.TWILIO)
        is None
    )
    assert carrier_service.require_registration(
        db, world["tenant"].id, Provider.CRAZYTEL
    ) == REGISTRATION


def test_buying_without_a_registered_address_says_what_to_do(db, tenant_factory):
    tenant = tenant_factory()
    with pytest.raises(ValidationError, match="emergency services"):
        carrier_service.require_registration(db, tenant.id, Provider.CRAZYTEL)


# ================================================================== rotation
@pytest.mark.asyncio
async def test_a_rotation_replacement_is_registered_and_bridged(db, world, bridge, monkeypatch):
    """A rotation that produced an unusable replacement would take the caller ID
    away at exactly the moment reputation says a working one is needed."""
    from app.providers.base import AvailableNumber, PurchasedNumber
    from app.services import numbers as number_service

    number = world["number"]
    seen: dict = {}

    class Carrier:
        async def search_numbers(self, query):
            return [
                AvailableNumber(
                    phone_number="+61283193099",
                    friendly_name="+61283193099",
                    country="AU",
                    region=query.state,
                )
            ]

        async def purchase_number(self, phone_number, *, voice_url=None, registration=None):
            seen["registration"] = registration
            return PurchasedNumber(
                phone_number=phone_number, provider_sid="61283193099", country="AU"
            )

    monkeypatch.setattr(
        number_service, "get_number_provider", lambda db, tenant_id, provider: Carrier()
    )

    replacement = await number_service._provision_replacement(db, number)

    assert seen["registration"] == REGISTRATION
    # And it can actually be dialled from.
    assert replacement.voice_engine_number_id is not None


# ============================================== verified against the live API
# On 2026-09-23 a real key was probed read-only. Two answers differed from what
# the adapter assumed, and these tests pin the corrected behaviour.
@pytest.mark.asyncio
async def test_states_are_the_carriers_accepted_codes_not_a_sample_of_inventory():
    """An unfiltered inventory search returns nothing live, and a filtered one
    is capped at ten, so states cannot be discovered from inventory. They are
    the carrier's published values for its ``state`` filter."""
    from app.core.errors import ValidationError

    carrier = FakeCarrier({})

    assert await carrier.list_states("AU") == ["ACT", "NSW", "NT", "QLD", "SA", "VIC", "WA"]
    assert await carrier.list_states("nz") == ["Nth Is", "Sth Is"]
    assert carrier.calls == []  # no request is spent on this

    with pytest.raises(ValidationError):
        await carrier.list_states("US")


@pytest.mark.asyncio
async def test_an_account_that_owns_no_numbers_lists_empty_rather_than_failing(monkeypatch):
    """The carrier answers 404 "No phone numbers found matching the specified
    criteria" for an account with no numbers yet (verified live). That is the
    ordinary state of a new organisation, not a fault to show them."""
    import httpx

    from app.providers import crazytel as ct

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/v1/phone-numbers"):
            return httpx.Response(
                404, json={"detail": "No phone numbers found matching the specified criteria"}
            )
        return httpx.Response(404, json={"detail": "Not Found"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        ct.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    carrier = ct.CrazytelProvider(ProviderCredentials(api_key="ct_test", tenant_owned=True))

    assert await carrier.list_owned_numbers() == []
    assert seen[0].headers["x-crazytel-api-key"] == "ct_test"

    # A 404 anywhere else is still surfaced: only the listing treats it as empty.
    with pytest.raises(ProviderError, match="Not Found"):
        await carrier.balance()


@pytest.mark.asyncio
async def test_one_unreadable_number_does_not_empty_the_search(caplog):
    """Live inventory contained 0914283169, valid in neither AU nor NZ. The
    other nine must still be offered; the odd one is logged and left out."""
    unreadable = {**AVAILABLE, "did_number": "0914283169", "state": None, "city": None}
    carrier = FakeCarrier(
        {("GET", "/v1/phone-numbers/available-numbers/"): [unreadable, AVAILABLE, unreadable]}
    )

    found = await carrier.search_numbers(NumberSearch(country="AU", state="NSW"))

    assert [item.phone_number for item in found] == ["+61283193000"]
    assert "crazytel_number_unreadable" in caplog.text


@pytest.mark.asyncio
async def test_a_reply_with_only_unreadable_numbers_says_so_not_nothing_found():
    unreadable = {**AVAILABLE, "did_number": "0914283169"}
    carrier = FakeCarrier({("GET", "/v1/phone-numbers/available-numbers/"): [unreadable]})

    with pytest.raises(ProviderError, match="could not be read"):
        await carrier.search_numbers(NumberSearch(country="AU", state="NSW"))


def test_inbound_gateways_cover_every_host_the_carrier_signals_from(monkeypatch):
    """Found live: calls to a connected number were answered "busy". Crazytel's
    one SIP domain resolves to a single server from any given place, but calls
    arrive from any of its regional proxies, and the engine matches an
    inbound call by source address. So every documented signalling host is
    resolved, deduplicated, and one that fails to resolve is skipped."""
    from app.services import carriers as carrier_service

    table = {
        "sip.biz.crazytel.net.au": ["139.84.173.22"],
        "sip.crazytel.net.au": ["139.84.173.22"],
        "brisbane.sip.crazytel.net.au": ["203.57.50.122"],
        "sydney.sip.crazytel.net.au": ["103.137.56.88"],
        "melbourne.sip.crazytel.net.au": ["103.140.134.239"],
    }

    def resolve(host):
        if host not in table:
            raise OSError(f"{host} could not be resolved")
        return table[host]

    monkeypatch.setattr(carrier_service, "public_ipv4_addresses", resolve)
    carrier = FakeCarrier({})

    addresses = carrier_service.signalling_addresses(carrier, "sip.biz.crazytel.net.au")

    assert addresses[0] == "139.84.173.22", "the trunk's own host comes first"
    assert set(addresses) == {"139.84.173.22", "203.57.50.122", "103.137.56.88", "103.140.134.239"}
    assert len(addresses) == 4, "duplicates removed, the unresolvable Perth host skipped"


@pytest.mark.asyncio
async def test_inbound_is_routed_to_the_trunk_specific_vapi_host_in_the_carriers_spelling():
    """Found live, twice. Vapi identifies the trunk an inbound call belongs
    to by the host it was sent to — ``<credential>.sip.vapi.ai`` — so the
    bare regional host is dropped unseen. And Crazytel's ``uri`` route needs
    ``user@host:port`` with no ``sip:`` prefix; it accepts the other spelling
    and then cannot deliver the call."""
    from app.providers.base import SipDestination
    from app.providers.vapi import VapiProvider

    destination = VapiProvider.inbound_sip_destination("0ba79cc6-cred", "+61370369710")
    assert destination == SipDestination(user="+61370369710", host="0ba79cc6-cred.sip.vapi.ai", port=5060)

    sent = {}
    carrier = FakeCarrier({("PATCH", "/v1/phone-numbers"): lambda **kw: sent.update(kw) or {}})
    await carrier.route_to_uri("+61370369710", destination=destination)
    assert sent["json"] == {
        "did_number": "61370369710",
        "primary_route": "uri",
        "primary_destination": "+61370369710@0ba79cc6-cred.sip.vapi.ai:5060",
    }

    with pytest.raises(ValidationError):
        await carrier.route_to_uri("+61370369710", destination=SipDestination(user="", host="sip.vapi.ai"))


@pytest.mark.asyncio
async def test_enabling_inbound_tells_vapi_where_to_report_and_what_to_present(db, world, bridge, monkeypatch):
    """Found live: the AI answered but this platform never heard about the
    call, because nothing had given Vapi a callback address. Connecting a
    number now hands Vapi the report address on the number itself, with a
    secret generated here — nothing for the organisation to set in Vapi."""
    from app.core.config import settings
    from app.core.security import decrypt_secret

    voice, carrier = bridge
    monkeypatch.setattr(settings, "public_base_url", "https://api.example.com")
    monkeypatch.setattr(carrier_service, "public_ipv4_addresses", lambda host: ["139.84.173.22"])
    row = db.execute(select(TenantSettings).where(TenantSettings.tenant_id == world["tenant"].id)).scalar_one()
    row.vapi_assistant_id = "asst-1"
    number = world["number"]
    await carrier_service.bridge_number(db, number=number)

    await carrier_service.enable_inbound(db, number=number)

    number_id, url, secret = voice.server
    assert number_id == "vapi-number-1"
    assert url == "https://api.example.com/api/v1/webhooks/vapi/report"
    assert len(secret) >= 32
    assert decrypt_secret(row.vapi_server_secret) == secret, "stored encrypted, so the webhook can check it"
    assert voice.assistant == ("vapi-number-1", "asst-1")
    from app.providers.base import SipDestination

    assert carrier.routed == [
        ("+61283193000", SipDestination(user="+61283193000", host="vapi-credential-1.sip.vapi.ai", port=5060))
    ]

    # Enabling again keeps the same secret: Vapi and the platform stay in step.
    await carrier_service.enable_inbound(db, number=number)
    assert voice.server[2] == secret


@pytest.mark.asyncio
async def test_enabling_inbound_without_a_public_address_still_routes_the_call(db, world, bridge, monkeypatch):
    from app.core.config import settings

    voice, carrier = bridge
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(carrier_service, "public_ipv4_addresses", lambda host: ["139.84.173.22"])
    row = db.execute(select(TenantSettings).where(TenantSettings.tenant_id == world["tenant"].id)).scalar_one()
    row.vapi_assistant_id = "asst-1"
    number = world["number"]
    await carrier_service.bridge_number(db, number=number)

    await carrier_service.enable_inbound(db, number=number)

    assert not hasattr(voice, "server"), "nowhere to report to, so nothing is set"
    assert carrier.routed, "the call is still answered by the AI"

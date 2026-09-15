"""Voice selection.

The behaviour worth protecting is not "we can list voices" — it is that the
list, the save-time check and the dialled call all agree about which voices an
engine can actually speak. SignalWire renders only ElevenLabs' stock catalogue;
Vapi renders anything in the connected account. Where those three disagree, an
operator picks a voice, saves it without complaint, and every lead in the
campaign fails with a provider error that names nothing they can act on.
"""
from __future__ import annotations

from typing import Optional

import pytest

from app.core.errors import ProviderNotConfiguredError, ValidationError
from app.core.security import encrypt_secret
from app.models import Campaign, CampaignStatus, Provider, Role, TenantSettings
from app.providers import markup
from app.providers.base import (
    AgentSpec,
    OutboundCallRequest,
    ProviderCredentials,
    VoiceSpec,
)
from app.providers.elevenlabs import Voice, VoiceModel, VoicePage
from app.providers.vapi import _voice_override
from app.schemas.models import VoiceSettings
from app.services import voices as voice_service


# ------------------------------------------------------------------ doubles
STOCK = Voice(
    voice_id="EXAVITQu4vr4xnSDxMaL",
    name="Sarah",
    category="premade",
    preview_url="https://storage.googleapis.com/eleven-public-prod/sample.mp3",
    labels={"accent": "american", "gender": "female"},
)
CLONED = Voice(voice_id="ownclone00000000000a", name="Priya (cloned)", category="cloned")

MODELS = [
    VoiceModel(
        model_id="eleven_flash_v2_5",
        name="Flash v2.5",
        can_use_style=True,
        can_use_speaker_boost=True,
        languages=(("en", "English"), ("de", "German")),
    ),
    VoiceModel(model_id="eleven_multilingual_v2", name="Multilingual v2"),
]


class StubCatalogue:
    """Stands in for ElevenLabs. Records what it was asked for."""

    def __init__(self, voices=(STOCK, CLONED), models=MODELS):
        self._voices = list(voices)
        self._models = list(models)
        self.requested_category: Optional[str] = "unset"

    async def list_voices(self, *, search=None, category=None, page_size=30, page_token=None):
        self.requested_category = category
        selected = [
            voice
            for voice in self._voices
            if category is None or voice.category == category
        ]
        return VoicePage(
            voices=tuple(selected),
            next_page_token=None,
            has_more=False,
            total_count=len(selected),
        )

    async def get_voice(self, voice_id: str) -> Voice:
        for voice in self._voices:
            if voice.voice_id == voice_id:
                return voice
        raise AssertionError(f"test asked for an unknown voice: {voice_id}")

    async def list_models(self):
        return list(self._models)


@pytest.fixture
def catalogue(monkeypatch) -> StubCatalogue:
    stub = StubCatalogue()
    monkeypatch.setattr(voice_service, "client", lambda db, tenant_id: stub)
    return stub


@pytest.fixture
def tenant(db, tenant_factory, user_factory):
    tenant = tenant_factory()
    user_factory(tenant, Role.ADMIN)
    return tenant


def _campaign(db, tenant, *, provider=Provider.SIGNALWIRE, voice=None) -> Campaign:
    campaign = Campaign(
        tenant_id=tenant.id,
        name=f"Campaign {provider.value}",
        provider=provider,
        status=CampaignStatus.DRAFT,
        agent_prompt="Hello.",
        voice_settings=voice,
    )
    db.add(campaign)
    db.flush()
    return campaign


# ======================================================== engine capabilities
def test_the_engines_disagree_about_custom_voices_and_say_so():
    """The whole feature rests on this distinction being declared, not guessed."""
    assert voice_service.supports_custom_voices(Provider.VAPI) is True
    assert voice_service.supports_custom_voices(Provider.SIGNALWIRE) is False


@pytest.mark.asyncio
async def test_signalwire_is_offered_only_stock_voices(db, tenant, catalogue):
    page, custom_ok = await voice_service.catalogue(
        db, tenant.id, provider=Provider.SIGNALWIRE
    )

    assert custom_ok is False
    assert [voice.voice_id for voice in page.voices] == [STOCK.voice_id]
    # Filtered upstream, where the paging happens: filtering after the fact
    # would leave has_more and the page size describing a different list.
    assert catalogue.requested_category == "premade"


@pytest.mark.asyncio
async def test_vapi_is_offered_the_whole_library(db, tenant, catalogue):
    page, custom_ok = await voice_service.catalogue(
        db, tenant.id, provider=Provider.VAPI
    )

    assert custom_ok is True
    assert {voice.voice_id for voice in page.voices} == {STOCK.voice_id, CLONED.voice_id}
    assert catalogue.requested_category is None


# ============================================================ save-time check
@pytest.mark.asyncio
async def test_a_cloned_voice_is_refused_for_signalwire_with_a_usable_reason(
    db, tenant, catalogue
):
    with pytest.raises(ValidationError) as raised:
        await voice_service.validate(
            db,
            tenant.id,
            provider=Provider.SIGNALWIRE,
            choice=VoiceSettings(voice_id=CLONED.voice_id),
        )

    message = str(raised.value)
    assert CLONED.name in message, "the operator should be told which voice"
    assert "Vapi" in message, "and what they can do instead"


@pytest.mark.asyncio
async def test_the_same_cloned_voice_is_accepted_for_vapi(db, tenant, catalogue):
    voice = await voice_service.validate(
        db, tenant.id, provider=Provider.VAPI, choice=VoiceSettings(voice_id=CLONED.voice_id)
    )
    assert voice.voice_id == CLONED.voice_id


@pytest.mark.asyncio
async def test_a_model_the_account_cannot_use_is_refused(db, tenant, catalogue):
    with pytest.raises(ValidationError, match="not an ElevenLabs speech model"):
        await voice_service.validate(
            db,
            tenant.id,
            provider=Provider.VAPI,
            choice=VoiceSettings(voice_id=STOCK.voice_id, model="eleven_imaginary_v9"),
        )


@pytest.mark.asyncio
async def test_a_real_model_passes(db, tenant, catalogue):
    await voice_service.validate(
        db,
        tenant.id,
        provider=Provider.VAPI,
        choice=VoiceSettings(voice_id=STOCK.voice_id, model="eleven_flash_v2_5"),
    )


# ================================================================ resolution
def test_a_campaign_voice_wins_over_the_organisation_default(db, tenant):
    db.add(
        TenantSettings(
            tenant_id=tenant.id, voice_settings={"voice_id": "orgdefault0000000000"}
        )
    )
    campaign = _campaign(db, tenant, voice={"voice_id": STOCK.voice_id})
    db.flush()

    resolved = voice_service.resolve(db, campaign)
    assert resolved.voice_id == STOCK.voice_id


def test_a_campaign_without_a_voice_inherits_the_organisation_default(db, tenant):
    db.add(
        TenantSettings(
            tenant_id=tenant.id,
            voice_settings={"voice_id": "orgdefault0000000000", "model": "eleven_flash_v2_5"},
        )
    )
    campaign = _campaign(db, tenant)
    db.flush()

    resolved = voice_service.resolve(db, campaign)
    assert resolved.voice_id == "orgdefault0000000000"
    assert resolved.model == "eleven_flash_v2_5"


def test_no_voice_anywhere_leaves_the_engine_alone(db, tenant):
    """The upgrade path: a deployment that never picks a voice keeps dialling
    exactly as it did, rather than being switched to some default of ours."""
    campaign = _campaign(db, tenant)
    assert voice_service.resolve(db, campaign) is None


def test_an_unreadable_stored_voice_does_not_stop_the_campaign_dialling(db, tenant):
    """A document that is wrong should cost the campaign its voice, not its
    ability to place calls."""
    campaign = _campaign(db, tenant, voice={"model": "eleven_flash_v2_5"})  # no voice_id
    assert voice_service.resolve(db, campaign) is None


# ============================================================== credentials
def test_the_organisations_own_key_is_preferred_and_owns_its_failures(db, tenant):
    db.add(
        TenantSettings(
            tenant_id=tenant.id, elevenlabs_api_key=encrypt_secret("sk_tenant_key")
        )
    )
    db.flush()

    resolved = voice_service.credentials(db, tenant.id)
    assert resolved.api_key == "sk_tenant_key"
    assert resolved.tenant_owned is True


def test_without_any_key_the_catalogue_says_what_to_do(db, tenant):
    with pytest.raises(ProviderNotConfiguredError, match="Add one under Settings"):
        voice_service.client(db, tenant.id)


# ========================================================= rendering per engine
def test_vapi_renders_the_voice_object_and_omits_what_was_not_chosen():
    """Vapi validates the override, and an explicit null is a value: sending
    one would replace the assistant's own setting with nothing."""
    payload = _voice_override(
        VoiceSpec(voice_id=STOCK.voice_id, model="eleven_flash_v2_5", stability=0.4)
    )

    assert payload == {
        "provider": "11labs",
        "voiceId": STOCK.voice_id,
        "model": "eleven_flash_v2_5",
        "stability": 0.4,
    }


def test_vapi_leaves_the_assistant_alone_when_no_voice_is_chosen():
    assert _voice_override(None) is None


def test_signalwire_renders_the_engine_dot_voice_colon_model_string():
    language = markup.swml_language(
        VoiceSpec(voice_id="Rachel", model="eleven_flash_v2_5", language="en-AU")
    )
    assert language == {
        "name": "en-AU",
        "code": "en-AU",
        "voice": "elevenlabs.Rachel:eleven_flash_v2_5",
    }


def test_signalwire_supplies_a_language_when_the_campaign_did_not():
    """SWML requires one alongside a voice, so omitting it would be rejected
    by the carrier rather than defaulted."""
    language = markup.swml_language(VoiceSpec(voice_id="Rachel"))
    assert language["code"] == markup.DEFAULT_LANGUAGE_TAG
    assert language["voice"] == "elevenlabs.Rachel"


@pytest.mark.parametrize(
    "voice_id",
    [
        "cartesia.other",          # would change the TTS engine
        "Rachel:eleven_english_v1",  # would change the model
        "a" * 200,
    ],
)
def test_a_voice_id_that_could_hijack_the_swml_string_is_refused(voice_id):
    """The voice travels as one "engine.voice:model" string, so a value with a
    "." or ":" in it selects something other than what was chosen. Refused
    rather than escaped: no legitimate identifier contains them."""
    with pytest.raises(ValidationError):
        markup.swml_language(VoiceSpec(voice_id=voice_id))


def test_an_empty_voice_id_means_no_voice_rather_than_an_error():
    """Both adapters read "no voice_id" as "leave the engine's own voice
    alone". An empty value cannot reach here from the API — the request schema
    requires one — so treating it as a failure would only break the fallback."""
    assert markup.swml_language(VoiceSpec(voice_id="")) is None
    assert _voice_override(VoiceSpec(voice_id="")) is None


def test_a_malformed_language_tag_is_refused():
    with pytest.raises(ValidationError, match="not a valid language tag"):
        markup.swml_language(VoiceSpec(voice_id="Rachel", language="english please"))


def test_the_swml_document_carries_the_voice_into_the_ai_verb():
    document = markup.swml_ai_agent(
        "Talk to the customer.",
        answer_first=False,
        voice=VoiceSpec(voice_id="Rachel", model="eleven_flash_v2_5", language="en-GB"),
    )
    ai_step = next(step["ai"] for step in document["sections"]["main"] if "ai" in step)
    assert ai_step["languages"] == [
        {"name": "en-GB", "code": "en-GB", "voice": "elevenlabs.Rachel:eleven_flash_v2_5"}
    ]


def test_a_document_without_a_voice_has_no_languages_key():
    document = markup.swml_ai_agent("Talk to the customer.", answer_first=False)
    ai_step = next(step["ai"] for step in document["sections"]["main"] if "ai" in step)
    assert "languages" not in ai_step


# ================================================== the whole path, end to end
def test_the_dialer_carries_the_campaign_voice_into_the_agent_spec(db, tenant):
    """The join that matters: what was saved on the campaign is what the
    adapter is handed when the lead is dialled."""
    from app.services import dialer

    campaign = _campaign(
        db,
        tenant,
        voice={"voice_id": "Rachel", "model": "eleven_flash_v2_5", "language": "en-AU"},
    )
    db.flush()

    spec = dialer.resolve_agent(db, campaign)

    assert isinstance(spec, AgentSpec)
    assert spec.voice == VoiceSpec(
        voice_id="Rachel", model="eleven_flash_v2_5", language="en-AU"
    )


@pytest.mark.asyncio
async def test_a_signalwire_dial_sends_the_chosen_voice_to_the_carrier(db, tenant):
    """From stored campaign settings to the SWML document on the wire."""
    from app.providers.signalwire import SignalWireProvider
    from app.services import dialer

    campaign = _campaign(db, tenant, voice={"voice_id": "Rachel", "language": "en-AU"})
    db.flush()

    sent: dict = {}

    provider = SignalWireProvider(
        ProviderCredentials(
            api_key="PT_test", project_id="project", space_url="example.signalwire.com"
        )
    )

    async def _capture(method, url, **kwargs):
        sent.update(kwargs.get("json") or {})
        return {"id": "call-1", "state": "created"}

    provider._send = _capture  # type: ignore[method-assign]

    await provider.place_call(
        OutboundCallRequest(
            to_number="+61406511984",
            from_number="+61345178340",
            agent=dialer.resolve_agent(db, campaign),
            reference="ref-1",
        )
    )

    ai_step = next(step["ai"] for step in sent["swml"]["sections"]["main"] if "ai" in step)
    assert ai_step["languages"] == [
        {"name": "en-AU", "code": "en-AU", "voice": "elevenlabs.Rachel"}
    ]

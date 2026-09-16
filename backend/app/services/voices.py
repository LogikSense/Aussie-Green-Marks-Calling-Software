"""Choosing, checking and applying the voice an agent speaks with.

Three jobs, all of which have to agree with each other:

1. **Offer** the voices an organisation may actually pick, given the engine the
   campaign dials through. SignalWire speaks only ElevenLabs' stock catalogue;
   Vapi speaks anything in the connected account. Offering a cloned voice for a
   SignalWire campaign would produce a campaign that dials and then sounds
   wrong — or fails — with nothing in the UI to explain why.
2. **Check** a selection at save time against the same rule, because the API is
   also reachable without the picker.
3. **Resolve** a campaign's voice at dial time, falling back to the
   organisation default and then to the engine's own setting.

The engine capability is read from the adapter's ``supports_custom_voices``
rather than branched on here, so a fifth engine declares its own answer and
this module does not change.
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings as app_settings
from app.core.errors import ProviderNotConfiguredError, ValidationError
from app.core.security import decrypt_secret
from app.models.calling import Campaign
from app.models.enums import Provider
from app.models.tenancy import TenantSettings
from app.providers.base import ProviderCredentials, VoiceSpec
from app.providers.elevenlabs import (
    STOCK_CATEGORY,
    ElevenLabsClient,
    Voice,
    VoiceModel,
    VoicePage,
)
from app.providers.registry import voice_engine_supports_custom_voices
from app.schemas.models import VoiceSettings

logger = logging.getLogger(__name__)


# ------------------------------------------------------------- credentials
def credentials(db: Session, tenant_id: int) -> ProviderCredentials:
    """The key this organisation browses voices with.

    Its own if it has connected one — which it must, to see or use its own
    cloned voices — otherwise the platform's, so an organisation that only ever
    wants a stock voice never has to open an ElevenLabs account. ``tenant_owned``
    travels with it so a rejection is reported to whoever can fix it.
    """
    row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()
    tenant_key = decrypt_secret(row.elevenlabs_api_key) if row else ""
    if tenant_key:
        return ProviderCredentials(api_key=tenant_key, tenant_owned=True)
    return ProviderCredentials(
        api_key=app_settings.elevenlabs_api_key.get_secret_value() or None,
        tenant_owned=False,
    )


def client(db: Session, tenant_id: int) -> ElevenLabsClient:
    """A catalogue client, or a configuration error naming the way out."""
    resolved = credentials(db, tenant_id)
    if not resolved.api_key:
        raise ProviderNotConfiguredError(
            "No ElevenLabs key is available. Add one under Settings to choose a "
            "voice, or ask an administrator to configure a platform key.",
            provider="ElevenLabs",
        )
    return ElevenLabsClient(resolved)


def supports_custom_voices(provider: Provider) -> bool:
    """Whether this engine can speak a voice from the organisation's own
    library. Asked of the adapter, so the answer cannot drift from the truth."""
    return voice_engine_supports_custom_voices(provider)


# ----------------------------------------------------------------- browsing
async def catalogue(
    db: Session,
    tenant_id: int,
    *,
    provider: Provider,
    search: Optional[str] = None,
    page_size: int = 30,
    page_token: Optional[str] = None,
) -> tuple[VoicePage, bool]:
    """One page of voices this organisation may use on this engine.

    An engine restricted to stock voices is served by asking ElevenLabs for
    that category rather than by fetching everything and discarding most of it:
    the filter belongs upstream, where the paging happens, or page two would be
    mostly empty and ``has_more`` would mean nothing.
    """
    custom_ok = supports_custom_voices(provider)
    page = await client(db, tenant_id).list_voices(
        search=search,
        category=None if custom_ok else STOCK_CATEGORY,
        page_size=page_size,
        page_token=page_token,
    )
    return page, custom_ok


async def models(db: Session, tenant_id: int) -> list[VoiceModel]:
    return await client(db, tenant_id).list_models()


# --------------------------------------------------------------- validating
async def validate(
    db: Session,
    tenant_id: int,
    *,
    provider: Provider,
    choice: VoiceSettings,
) -> Voice:
    """Confirm a selection is real and speakable, or say why not.

    Checked against the live catalogue, not a pattern: an id of the right shape
    that no longer exists is exactly the failure this prevents, and it would
    otherwise only surface as a provider error partway through a campaign.
    """
    voice = await client(db, tenant_id).get_voice(choice.voice_id)
    if not voice.is_stock and not supports_custom_voices(provider):
        raise ValidationError(
            f"{voice.name} is one of your own ElevenLabs voices, and "
            f"{provider.value} can only speak ElevenLabs' stock voices. Choose a "
            "stock voice for this campaign, or run it through Vapi."
        )

    if choice.model:
        available = {model.model_id for model in await models(db, tenant_id)}
        if choice.model not in available:
            raise ValidationError(
                f"{choice.model} is not an ElevenLabs speech model available to "
                "this account."
            )
    return voice


# ---------------------------------------------------------------- resolving
def _settings_for(db: Session, tenant_id: int) -> Optional[dict]:
    row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()
    return row.voice_settings if row else None


def _spec(stored: Optional[dict], *, stock: bool = True) -> Optional[VoiceSpec]:
    """Turn a stored document into a dial-time spec, or None.

    A malformed document is dropped with a log line rather than raised: it
    reached the database through a validated endpoint, so if it is wrong now the
    campaign should still run on the engine's default voice instead of being
    unable to dial at all.
    """
    if not stored:
        return None
    try:
        parsed = VoiceSettings.model_validate(stored)
    except Exception:
        logger.warning("voice_settings_unreadable stored=%s", str(stored)[:200])
        return None
    return VoiceSpec(
        voice_id=parsed.voice_id,
        model=parsed.model,
        language=parsed.language,
        stability=parsed.stability,
        similarity_boost=parsed.similarity_boost,
        style=parsed.style,
        speaker_boost=parsed.speaker_boost,
        stock=stock,
    )


def resolve(db: Session, campaign: Campaign) -> Optional[VoiceSpec]:
    """The voice this campaign should dial with.

    Campaign first, then the organisation default, then None — which leaves the
    engine speaking with whatever it is already configured to use, so a
    deployment that never touches voices behaves exactly as before.
    """
    return _spec(campaign.voice_settings) or _spec(
        _settings_for(db, campaign.tenant_id)
    )


def resolve_for_tenant(db: Session, tenant_id: int) -> Optional[VoiceSpec]:
    """The organisation default, for a call placed outside any campaign."""
    return _spec(_settings_for(db, tenant_id))

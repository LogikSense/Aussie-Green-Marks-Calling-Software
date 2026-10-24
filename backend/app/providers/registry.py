"""Provider construction.

One place resolves "which provider, with whose credentials". Call sites ask for
a capability and a tenant; they never branch on a provider name, and they never
read credentials themselves.

Credential ownership differs by provider and that difference is meaningful:

* **Vapi and Crazytel** are tenant-owned. The organisation supplies its own API
  key, so a missing or rejected key is reported as their configuration to fix —
  and Crazytel's 60-request-a-minute quota is spent per organisation rather than
  shared across the whole platform.
* **Twilio, SignalWire, Telnyx** are platform-owned carrier accounts. Numbers
  bought through them are allocated to tenants, so a failure is ours.

Because ownership now differs *within* the number providers as well as between
capabilities, :func:`get_number_provider` takes a tenant the way
:func:`get_voice_provider` always has. No call site decides whose key to use.
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import ProviderNotConfiguredError
from app.core.security import decrypt_secret
from app.models.enums import Provider
from app.models.tenancy import TenantSettings
from app.providers.base import NumberProvider, ProviderCredentials, VoiceProvider
from app.providers.crazytel import CrazytelProvider
from app.providers.signalwire import SignalWireProvider
from app.providers.telnyx import TelnyxProvider
from app.providers.twilio import TwilioProvider
from app.providers.vapi import VapiProvider

logger = logging.getLogger(__name__)

#: Providers that can run an AI agent on a call, and the adapter each one is
#: served by. Capability questions that do not need credentials — "can this
#: engine speak a cloned voice?" — are answered from the class, so asking does
#: not fail for an engine whose key has not been entered yet.
VOICE_ENGINES = {
    Provider.VAPI: VapiProvider,
    Provider.SIGNALWIRE: SignalWireProvider,
}
VOICE_PROVIDERS = tuple(VOICE_ENGINES)
#: Providers that can supply phone numbers, and the adapter each is served by.
NUMBER_ENGINES = {
    Provider.TWILIO: TwilioProvider,
    Provider.SIGNALWIRE: SignalWireProvider,
    Provider.TELNYX: TelnyxProvider,
    Provider.CRAZYTEL: CrazytelProvider,
}
NUMBER_PROVIDERS = tuple(NUMBER_ENGINES)

#: Carriers whose credentials belong to the organisation rather than to us.
TENANT_OWNED = (Provider.VAPI, Provider.CRAZYTEL)


def platform_credentials(provider: Provider) -> ProviderCredentials:
    if provider is Provider.TWILIO:
        return ProviderCredentials(
            account_sid=settings.twilio_account_sid,
            auth_token=settings.twilio_auth_token.get_secret_value(),
        )
    if provider is Provider.SIGNALWIRE:
        return ProviderCredentials(
            api_key=settings.signalwire_api_token.get_secret_value(),
            project_id=settings.signalwire_project_id,
            space_url=settings.signalwire_space_url,
        )
    if provider is Provider.TELNYX:
        return ProviderCredentials(api_key=settings.telnyx_api_key.get_secret_value())
    raise ProviderNotConfiguredError(
        f"{provider.value} has no platform credentials.", provider=provider.value
    )


#: Where each tenant-owned provider's key is stored.
_TENANT_KEY_FIELD = {
    Provider.VAPI: "vapi_api_key",
    Provider.CRAZYTEL: "crazytel_api_key",
}


def tenant_credentials(db: Session, tenant_id: int, provider: Provider) -> ProviderCredentials:
    field = _TENANT_KEY_FIELD.get(provider)
    if field is None:
        return platform_credentials(provider)

    row = (
        db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant_id).one_or_none()
    )
    api_key = decrypt_secret(getattr(row, field)) if row else ""
    return ProviderCredentials(
        api_key=api_key or None, tenant_owned=True, tenant_id=tenant_id
    )


def get_voice_provider(db: Session, tenant_id: int, provider: Provider) -> VoiceProvider:
    """A provider that can place AI calls for this tenant."""
    if provider is Provider.VAPI:
        return VapiProvider(tenant_credentials(db, tenant_id, Provider.VAPI))
    if provider is Provider.SIGNALWIRE:
        return SignalWireProvider(platform_credentials(Provider.SIGNALWIRE))
    raise ProviderNotConfiguredError(
        f"{provider.value} cannot place AI calls. Choose Vapi or SignalWire "
        "as the voice engine.",
        provider=provider.value,
    )


def voice_engine_supports_custom_voices(provider: Provider) -> bool:
    """Whether this engine resolves voices from an organisation's own
    ElevenLabs library, or only ElevenLabs' stock catalogue.

    Read from the adapter class rather than an instance: it is a fact about the
    engine, not about anyone's credentials.
    """
    engine = VOICE_ENGINES.get(provider)
    if engine is None:
        raise ProviderNotConfiguredError(
            f"{provider.value} cannot place AI calls.", provider=provider.value
        )
    return bool(engine.supports_custom_voices)


def get_number_provider(
    db: Session, tenant_id: int, provider: Provider
) -> NumberProvider:
    """A provider that can manage phone-number inventory for this tenant."""
    engine = NUMBER_ENGINES.get(provider)
    if engine is None:
        raise ProviderNotConfiguredError(
            f"{provider.value} does not supply phone numbers.", provider=provider.value
        )
    return engine(tenant_credentials(db, tenant_id, provider))


def number_engine(provider: Provider) -> type:
    """The adapter class, for capability questions that need no credentials."""
    engine = NUMBER_ENGINES.get(provider)
    if engine is None:
        raise ProviderNotConfiguredError(
            f"{provider.value} does not supply phone numbers.", provider=provider.value
        )
    return engine


def get_twilio() -> TwilioProvider:
    """Twilio specifically, for call control and conferences.

    Separate from :func:`get_number_provider` because conference supervision and
    softphone transport are Twilio-specific capabilities rather than part of the
    provider-neutral number contract.
    """
    return TwilioProvider(platform_credentials(Provider.TWILIO))


def configured_number_providers(db: Session, tenant_id: int) -> list[Provider]:
    """Which number providers this organisation can actually use.

    Drives the provider tabs in the UI, so an operator is not offered a tab
    that will only ever return a configuration error. Tenant-owned carriers
    appear only once that organisation has entered a key.
    """
    available = []
    if settings.twilio_rest_configured:
        available.append(Provider.TWILIO)
    if settings.signalwire_configured:
        available.append(Provider.SIGNALWIRE)
    if settings.telnyx_configured:
        available.append(Provider.TELNYX)
    if tenant_credentials(db, tenant_id, Provider.CRAZYTEL).api_key:
        available.append(Provider.CRAZYTEL)
    return available


def configured_voice_providers(db: Session, tenant_id: int) -> list[Provider]:
    available = []
    credentials = tenant_credentials(db, tenant_id, Provider.VAPI)
    if credentials.api_key:
        available.append(Provider.VAPI)
    if settings.signalwire_configured:
        available.append(Provider.SIGNALWIRE)
    return available


def strictest_voice_engine(db: Session, tenant_id: int, fallback: Optional[Provider] = None) -> Provider:
    """The engine a definition shared across engines must satisfy.

    The organisation default and every call process can run on any engine the
    organisation dials with, so a voice or hand-off in them is checked against
    the least capable one; otherwise switching engines would silently inherit
    something the new engine cannot do.
    """
    engines = configured_voice_providers(db, tenant_id) or [fallback or Provider.SIGNALWIRE]
    return min(
        engines,
        key=lambda engine: (
            bool(VOICE_ENGINES[engine].supports_custom_voices),
            bool(VOICE_ENGINES[engine].supports_warm_handoff),
        ),
    )

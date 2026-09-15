"""Provider construction.

One place resolves "which provider, with whose credentials". Call sites ask for
a capability and a tenant; they never branch on a provider name, and they never
read credentials themselves.

Credential ownership differs by provider and that difference is meaningful:

* **Vapi** is tenant-owned. The organisation supplies its own API key, so a
  missing or rejected key is reported as their configuration to fix.
* **Twilio, SignalWire, Telnyx** are platform-owned carrier accounts. Numbers
  bought through them are allocated to tenants, so a failure is ours.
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
#: Providers that can supply phone numbers.
NUMBER_PROVIDERS = (Provider.TWILIO, Provider.SIGNALWIRE, Provider.TELNYX)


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


def tenant_credentials(db: Session, tenant_id: int, provider: Provider) -> ProviderCredentials:
    if provider is not Provider.VAPI:
        return platform_credentials(provider)

    row = (
        db.query(TenantSettings).filter(TenantSettings.tenant_id == tenant_id).one_or_none()
    )
    api_key = decrypt_secret(row.vapi_api_key) if row else ""
    return ProviderCredentials(api_key=api_key or None, tenant_owned=True)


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


def get_number_provider(provider: Provider) -> NumberProvider:
    """A provider that can manage phone-number inventory."""
    if provider is Provider.TWILIO:
        return TwilioProvider(platform_credentials(Provider.TWILIO))
    if provider is Provider.SIGNALWIRE:
        return SignalWireProvider(platform_credentials(Provider.SIGNALWIRE))
    if provider is Provider.TELNYX:
        return TelnyxProvider(platform_credentials(Provider.TELNYX))
    raise ProviderNotConfiguredError(
        f"{provider.value} does not supply phone numbers.", provider=provider.value
    )


def get_twilio() -> TwilioProvider:
    """Twilio specifically, for call control and conferences.

    Separate from :func:`get_number_provider` because conference supervision and
    softphone transport are Twilio-specific capabilities rather than part of the
    provider-neutral number contract.
    """
    return TwilioProvider(platform_credentials(Provider.TWILIO))


def configured_number_providers() -> list[Provider]:
    """Which number providers this deployment can actually use.

    Drives the provider tabs in the UI, so an operator is not offered a tab
    that will only ever return a configuration error.
    """
    available = []
    if settings.twilio_rest_configured:
        available.append(Provider.TWILIO)
    if settings.signalwire_configured:
        available.append(Provider.SIGNALWIRE)
    if settings.telnyx_configured:
        available.append(Provider.TELNYX)
    return available


def configured_voice_providers(db: Session, tenant_id: int) -> list[Provider]:
    available = []
    credentials = tenant_credentials(db, tenant_id, Provider.VAPI)
    if credentials.api_key:
        available.append(Provider.VAPI)
    if settings.signalwire_configured:
        available.append(Provider.SIGNALWIRE)
    return available

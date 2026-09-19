"""Organisation settings.

Credentials are write-only. ``GET`` returns a masked tail so an operator can
confirm *which* key is stored without the value being readable — the previous
endpoint returned every API key in full to the browser on page load.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter

from app.core.config import settings as app_settings
from app.core.deps import AdminScope, Scope
from app.core.errors import ValidationError
from app.core.http import validate_url
from app.core.security import decrypt_secret, encrypt_secret, mask_secret
from app.models.enums import Provider
from app.models.tenancy import TenantSettings
from app.providers.registry import (
    VOICE_ENGINES,
    configured_number_providers,
    configured_voice_providers,
)
from app.schemas.common import Acknowledged
from app.schemas.models import (
    EngineCapabilitiesOut,
    TenantSettingsOut,
    TenantSettingsUpdate,
    VoiceSettings,
)
from app.services import (
    carriers as carrier_service,
    chatwoot as chatwoot_service,
    handoffs as handoff_service,
    voices as voice_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])


def _row(scope: Scope) -> TenantSettings:
    row = scope.db.execute(scope.query(TenantSettings)).scalar_one_or_none()
    if row is None:
        row = TenantSettings(tenant_id=scope.tenant_id)
        scope.db.add(row)
        scope.db.flush()
    return row


def _to_out(scope: Scope, row: TenantSettings) -> TenantSettingsOut:
    return TenantSettingsOut(
        voice_ai_provider=row.voice_ai_provider,
        ai_agent_prompt=row.ai_agent_prompt,
        vapi_assistant_id=row.vapi_assistant_id,
        vapi_phone_number_id=row.vapi_phone_number_id,
        crm_endpoint=row.crm_endpoint,
        webhook_url=row.webhook_url,
        chatwoot_url=row.chatwoot_url,
        chatwoot_account_id=row.chatwoot_account_id,
        auto_rotation_enabled=row.auto_rotation_enabled,
        min_health_threshold=row.min_health_threshold,
        voice_settings=row.voice_settings,
        handoff_settings=row.handoff_settings,
        vapi_api_key_masked=mask_secret(decrypt_secret(row.vapi_api_key)),
        elevenlabs_api_key_masked=mask_secret(decrypt_secret(row.elevenlabs_api_key)),
        crazytel_api_key_masked=mask_secret(decrypt_secret(row.crazytel_api_key)),
        carrier_registered=carrier_service.registration_for(scope.db, scope.tenant_id)
        is not None,
        voice_catalogue_available=bool(
            voice_service.credentials(scope.db, scope.tenant_id).api_key
        ),
        crm_api_key_masked=mask_secret(decrypt_secret(row.crm_api_key)),
        chatwoot_access_token_masked=mask_secret(decrypt_secret(row.chatwoot_access_token)),
        available_voice_providers=configured_voice_providers(scope.db, scope.tenant_id),
        available_number_providers=configured_number_providers(scope.db, scope.tenant_id),
        webhooks_reachable=app_settings.public_base_url.startswith("https://"),
    )


async def _checked_default_voice(
    scope: AdminScope, row: TenantSettings, choice: Optional[VoiceSettings]
) -> Optional[dict]:
    """Validate the organisation default against the engine it will run on.

    The default has to be speakable by every engine the organisation actually
    dials with, so it is checked against the most restrictive one rather than
    against a single chosen engine — otherwise switching a campaign from Vapi
    to SignalWire would silently inherit a voice SignalWire cannot speak.
    """
    if choice is None:
        return None

    await voice_service.validate(
        scope.db, scope.tenant_id, provider=_strictest_engine(scope, row), choice=choice
    )
    return choice.model_dump(exclude_none=True)


def _strictest_engine(scope: AdminScope, row: TenantSettings) -> Provider:
    """The engine an organisation-wide default must satisfy.

    A default has to be usable by every engine the organisation dials with, so
    it is checked against the least capable one — otherwise switching a
    campaign between engines would silently inherit something the new engine
    cannot do.
    """
    engines = configured_voice_providers(scope.db, scope.tenant_id) or [
        Provider(row.voice_ai_provider) if row.voice_ai_provider else Provider.SIGNALWIRE
    ]
    return min(
        engines,
        key=lambda engine: (
            voice_service.supports_custom_voices(engine),
            handoff_service.supports_warm_handoff(engine),
        ),
    )


@router.get("/engines", response_model=list[EngineCapabilitiesOut])
def list_engines(scope: Scope) -> list[EngineCapabilitiesOut]:
    """Every voice engine this platform knows, with what each can do.

    Read from the adapter classes rather than a table, so an engine added
    later describes itself here without this endpoint changing. Listed
    regardless of whether the organisation has configured the engine — the
    interface needs the answer while a campaign is still being set up.
    """
    return [
        EngineCapabilitiesOut(
            provider=provider,
            supports_custom_voices=bool(engine.supports_custom_voices),
            supports_warm_handoff=bool(engine.supports_warm_handoff),
        )
        for provider, engine in VOICE_ENGINES.items()
    ]


@router.get("", response_model=TenantSettingsOut)
def get_settings(scope: Scope) -> TenantSettingsOut:
    return _to_out(scope, _row(scope))


@router.put("", response_model=TenantSettingsOut)
async def update_settings(data: TenantSettingsUpdate, scope: AdminScope) -> TenantSettingsOut:
    """Update settings.

    A credential field that is omitted is left alone; sending an empty string
    clears it. Without that distinction, loading a masked value and saving the
    form would overwrite the real key with asterisks.
    """
    row = _row(scope)
    payload = data.model_dump(exclude_unset=True)

    if (provider := payload.pop("voice_ai_provider", None)) is not None:
        available = configured_voice_providers(scope.db, scope.tenant_id)
        # Allow selecting Vapi while its key is being set in the same request.
        if provider not in available and not (
            provider.value == "vapi" and payload.get("vapi_api_key")
        ):
            raise ValidationError(
                f"{provider.value} is not available. Add its credentials first."
            )
        row.voice_ai_provider = provider.value

    for field in ("crm_endpoint", "webhook_url"):
        if (url := payload.pop(field, None)) is not None:
            row_value = (url or "").strip()
            if row_value:
                # Checked now rather than at call time, so a mistyped host is a
                # save-time error the operator can see, not a silent failure
                # during a campaign.
                validate_url(row_value)
            setattr(row, field, row_value)

    if (chatwoot_url := payload.pop("chatwoot_url", None)) is not None:
        row.chatwoot_url = (
            chatwoot_service.validate_base_url(chatwoot_url) if chatwoot_url.strip() else ""
        )

    # An organisation-wide voice is checked against the engine it will actually
    # be spoken by, so the default cannot be one the configured engine refuses.
    if "voice_settings" in payload:
        payload.pop("voice_settings")
        row.voice_settings = await _checked_default_voice(scope, row, data.voice_settings)

    if "handoff_settings" in payload:
        payload.pop("handoff_settings")
        row.handoff_settings = (
            handoff_service.validate(
                provider=_strictest_engine(scope, row), choice=data.handoff_settings
            ).model_dump(exclude_none=True)
            if data.handoff_settings is not None
            else None
        )
        scope.db.flush()
        await handoff_service.sync_engine_for_tenant(scope.db, scope.tenant_id)

    for field in (
        "vapi_api_key",
        "crm_api_key",
        "chatwoot_access_token",
        "elevenlabs_api_key",
        "crazytel_api_key",
    ):
        if (secret := payload.pop(field, None)) is not None:
            setattr(row, field, encrypt_secret(secret))

    for field, value in payload.items():
        if value is not None:
            setattr(row, field, value)

    scope.commit()
    logger.info("settings_updated tenant_id=%s fields=%s", scope.tenant_id, sorted(data.model_dump(exclude_unset=True)))
    return _to_out(scope, row)


@router.post("/test/vapi", response_model=Acknowledged)
async def test_vapi(scope: AdminScope) -> Acknowledged:
    """Confirm the stored Vapi credentials work."""
    from app.providers.registry import get_voice_provider

    provider = get_voice_provider(scope.db, scope.tenant_id, Provider.VAPI)
    assistants = await provider.list_assistants()
    return Acknowledged(
        message=(
            f"Connected. {len(assistants)} assistant"
            f"{'s' if len(assistants) != 1 else ''} available."
        )
    )


@router.post("/test/chatwoot", response_model=Acknowledged)
async def test_chatwoot(scope: AdminScope) -> Acknowledged:
    config = chatwoot_service.require_config(scope.db, scope.tenant_id)
    result = await chatwoot_service.ChatwootClient(config).verify()
    return Acknowledged(
        message=f"Connected. {result['open_conversations']} open conversations."
    )

"""Organisation settings.

Credentials are write-only. ``GET`` returns a masked tail so an operator can
confirm *which* key is stored without the value being readable — the previous
endpoint returned every API key in full to the browser on page load.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter

from app.core.config import settings as app_settings
from app.core.deps import AdminScope, Scope
from app.core.errors import ValidationError
from app.core.http import validate_url
from app.core.security import decrypt_secret, encrypt_secret, mask_secret
from app.models.tenancy import TenantSettings
from app.providers.registry import configured_number_providers, configured_voice_providers
from app.schemas.common import Acknowledged
from app.schemas.models import TenantSettingsOut, TenantSettingsUpdate
from app.services import chatwoot as chatwoot_service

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
        vapi_api_key_masked=mask_secret(decrypt_secret(row.vapi_api_key)),
        crm_api_key_masked=mask_secret(decrypt_secret(row.crm_api_key)),
        chatwoot_access_token_masked=mask_secret(decrypt_secret(row.chatwoot_access_token)),
        available_voice_providers=configured_voice_providers(scope.db, scope.tenant_id),
        available_number_providers=configured_number_providers(),
        webhooks_reachable=app_settings.public_base_url.startswith("https://"),
    )


@router.get("", response_model=TenantSettingsOut)
def get_settings(scope: Scope) -> TenantSettingsOut:
    return _to_out(scope, _row(scope))


@router.put("", response_model=TenantSettingsOut)
def update_settings(data: TenantSettingsUpdate, scope: AdminScope) -> TenantSettingsOut:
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

    for field in ("vapi_api_key", "crm_api_key", "chatwoot_access_token"):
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
    from app.models.enums import Provider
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

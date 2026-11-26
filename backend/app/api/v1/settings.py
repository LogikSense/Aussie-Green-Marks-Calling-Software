"""Organisation settings.

Credentials are write-only. ``GET`` returns a masked tail so an operator can
confirm *which* key is stored without the value being readable — the previous
endpoint returned every API key in full to the browser on page load.
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, Request

from sqlalchemy import func, select

from app.core.config import settings as app_settings
from app.core.deps import AdminScope, Scope
from app.core.errors import ValidationError
from app.core.http import validate_url
from app.core.security import decrypt_secret, encrypt_secret, mask_secret
from app.models.enums import Provider, WebhookDeliveryStatus, WebhookEvent
from app.models.tenancy import TenantSettings, WebhookDelivery
from app.providers.registry import (
    strictest_voice_engine,
    VOICE_ENGINES,
    configured_number_providers,
    configured_voice_providers,
)
from app.schemas.common import Acknowledged
from app.schemas.common import Page, PageParams
from app.schemas.models import (
    EngineCapabilitiesOut,
    TenantSettingsOut,
    TenantSettingsUpdate,
    VapiConnectionTest,
    VoiceSettings,
    WebhookDeliveryDetailOut,
    WebhookDeliveryOut,
    WebhookEventOut,
    WebhookTestOut,
)
from app.services import (
    processes as process_service,
    calls as call_service,
    carriers as carrier_service,
    chatwoot as chatwoot_service,
    events,
    handoffs as handoff_service,
    voices as voice_service,
    webhooks as webhook_service,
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
        webhook_events=[WebhookEvent(item) for item in row.webhook_events] if row.webhook_events is not None else None,
        webhook_secret_set=bool(decrypt_secret(row.webhook_secret)),
        low_balance_threshold=row.low_balance_threshold or Decimal("0"),
        default_process_id=row.default_process_id,
        vapi_api_key_masked=mask_secret(decrypt_secret(row.vapi_api_key)),
        elevenlabs_api_key_masked=mask_secret(decrypt_secret(row.elevenlabs_api_key)),
        crazytel_api_key_masked=mask_secret(decrypt_secret(row.crazytel_api_key)),
        carrier_registered=carrier_service.registration_for(scope.db, scope.tenant_id)
        is not None,
        voice_catalogue_available=bool(
            voice_service.credentials(scope.db, scope.tenant_id).api_key
        ),
        capture_field_limit=app_settings.capture_field_limit,
        capture_guidance_limit=app_settings.capture_guidance_limit,
        crm_api_key_masked=mask_secret(decrypt_secret(row.crm_api_key)),
        chatwoot_access_token_masked=mask_secret(decrypt_secret(row.chatwoot_access_token)),
        chatwoot_webhook_secret_set=bool(decrypt_secret(row.chatwoot_webhook_secret)),
        chatwoot_webhook_url=call_service.callback_url(f"/api/v1/webhooks/chatwoot/{scope.tenant_id}") or "",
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
    return strictest_voice_engine(
        scope.db,
        scope.tenant_id,
        Provider(row.voice_ai_provider) if row.voice_ai_provider else None,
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

    default_changed = False
    if "default_process_id" in payload:
        process_id = payload.pop("default_process_id")
        if process_id is not None:
            process_service.get(scope.db, scope.tenant_id, process_id)
        default_changed = process_id != row.default_process_id
        row.default_process_id = process_id

    if "webhook_events" in payload:
        chosen = payload.pop("webhook_events")
        row.webhook_events = [item.value for item in chosen] if chosen is not None else None

    for field in (
        "vapi_api_key",
        "crm_api_key",
        "chatwoot_access_token",
        "chatwoot_webhook_secret",
        "webhook_secret",
        "elevenlabs_api_key",
        "crazytel_api_key",
    ):
        if (secret := payload.pop(field, None)) is not None:
            try:
                setattr(row, field, encrypt_secret(secret))
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

    for field, value in payload.items():
        if value is not None:
            setattr(row, field, value)

    scope.commit()
    if default_changed:
        # Numbers without a process of their own answer with the default.
        await carrier_service.repoint_inbound_assistants(scope.db, tenant_id=scope.tenant_id)
        scope.commit()
    logger.info(
        "settings_updated tenant_id=%s fields=%s",
        scope.tenant_id,
        sorted(data.model_fields_set),
    )
    return _to_out(scope, row)


# ---------------------------------------------------------------- webhooks
@router.get("/webhooks/events", response_model=list[WebhookEventOut])
def list_webhook_events(scope: Scope) -> list[WebhookEventOut]:
    """The catalogue: every event this platform can send, with what it means."""
    return [
        WebhookEventOut(event=event, description=events.EVENT_DESCRIPTIONS[event])
        for event in WebhookEvent
    ]


@router.get("/webhooks/deliveries", response_model=Page[WebhookDeliveryOut])
def list_webhook_deliveries(
    scope: AdminScope,
    params: Annotated[PageParams, Depends()],
    status_filter: Optional[WebhookDeliveryStatus] = Query(None, alias="status"),
    event: Optional[WebhookEvent] = None,
) -> Page[WebhookDeliveryOut]:
    query = scope.query(WebhookDelivery)
    if status_filter is not None:
        query = query.where(WebhookDelivery.status == status_filter)
    if event is not None:
        query = query.where(WebhookDelivery.event == event)
    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = scope.db.execute(
        query.order_by(WebhookDelivery.created_at.desc(), WebhookDelivery.id.desc())
        .offset(params.offset).limit(params.limit)
    ).scalars().all()
    return Page.of([WebhookDeliveryOut.model_validate(row) for row in rows], total=total, params=params)


@router.get("/webhooks/deliveries/{delivery_id}", response_model=WebhookDeliveryDetailOut)
def get_webhook_delivery(delivery_id: int, scope: AdminScope) -> WebhookDeliveryDetailOut:
    row = scope.get(WebhookDelivery, delivery_id, label="Delivery")
    return WebhookDeliveryDetailOut.model_validate(row)


@router.post("/webhooks/deliveries/{delivery_id}/redeliver", response_model=WebhookDeliveryOut)
def redeliver_webhook(delivery_id: int, scope: AdminScope) -> WebhookDeliveryOut:
    """Queue an event again from attempt one — after fixing the endpoint."""
    row = scope.get(WebhookDelivery, delivery_id, label="Delivery")
    webhook_service.redeliver(row)
    scope.commit()
    from app.workers.dialer import request_pass

    request_pass()
    return WebhookDeliveryOut.model_validate(row)


@router.post("/webhooks/test", response_model=WebhookTestOut)
async def test_webhook(scope: AdminScope) -> WebhookTestOut:
    """Send a test event now and report what the endpoint said.

    Delivered inline rather than queued, so the operator sees the answer on
    the same click; it is recorded like any other delivery.
    """
    delivery = events.emit(
        scope.db,
        tenant_id=scope.tenant_id,
        event=WebhookEvent.WEBHOOK_TEST,
        data={"message": "If you can read this, the endpoint and secret are set up correctly."},
        force=True,
    )
    if delivery is None:
        raise ValidationError("Add a webhook URL first.")
    delivered = await webhook_service.deliver(scope.db, delivery)
    scope.commit()
    return WebhookTestOut(
        delivered=delivered,
        status_code=delivery.last_status_code,
        error=delivery.last_error,
        delivery_id=delivery.id,
    )


@router.post("/test/vapi", response_model=Acknowledged)
async def test_vapi(scope: AdminScope, request: Request) -> Acknowledged:
    """Confirm a Vapi key works.

    A key in the body is probed and not stored, so Test can be used on the
    value currently typed. With no key, the organisation's saved key is used.
    An empty body stays valid so an older client can still test the saved key.
    """
    from app.providers.base import ProviderCredentials
    from app.providers.registry import get_voice_provider
    from app.providers.vapi import VapiProvider

    raw = await request.body()
    typed = ""
    if raw:
        typed = (VapiConnectionTest.model_validate_json(raw).api_key or "").strip()
    if typed:
        provider = VapiProvider(ProviderCredentials(api_key=typed, tenant_owned=True))
    else:
        provider = get_voice_provider(scope.db, scope.tenant_id, Provider.VAPI)
    assistants = await provider.list_assistants()
    message = (
        f"Connected. {len(assistants)} assistant"
        f"{'s' if len(assistants) != 1 else ''} available."
    )
    if typed:
        message += " Save changes so calls use this key."
    return Acknowledged(message=message)


@router.post("/test/chatwoot", response_model=Acknowledged)
async def test_chatwoot(scope: AdminScope) -> Acknowledged:
    config = chatwoot_service.require_config(scope.db, scope.tenant_id)
    result = await chatwoot_service.ChatwootClient(config).verify()
    return Acknowledged(
        message=f"Connected. {result['open_conversations']} open conversations."
    )

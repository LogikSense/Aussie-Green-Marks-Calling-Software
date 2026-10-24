"""Carrier registration, trunks, and the bridge to a voice engine.

Some carriers sell a number and place the call. Crazytel sells the number and
the *transport*, and something else places the call — so a Crazytel number is
inert until three things exist and agree:

1. a **registration** — the service address and account holder the number is
   bought against, which is what emergency services are given;
2. a **trunk** at the carrier, with a secret the carrier shows exactly once;
3. a **bridge**: that trunk registered with the voice engine, and each number
   registered against the credential the engine gave back.

This module owns those three steps and nothing else. It is deliberately not in
``services.numbers``: that module is about inventory — which numbers exist, who
holds them, how healthy they are — and it stays carrier-neutral. Asking whether
a number needs a trunk is a carrier question, answered by the adapter's
``requires_registration`` rather than by a branch here.

The per-account request quota is enforced on our side as well as theirs: a busy
number-search screen must not be able to spend an organisation's whole minute
and make their next purchase fail.
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import (
    ConflictError,
    ProviderError,
    ProviderNotConfiguredError,
    ValidationError,
)
from app.core.http import public_ipv4_addresses
from app.services.calls import callback_url
from app.core.security import decrypt_secret, encrypt_secret
from app.models.enums import Provider
from app.models.telephony import CarrierTrunk, PhoneNumber
from app.models.tenancy import TenantSettings
from app.providers.base import NumberRegistration, SipTrunk
from app.providers.crazytel import generate_trunk_password
from app.providers.registry import get_number_provider, get_voice_provider, number_engine

logger = logging.getLogger(__name__)

#: Which engine dials out over a bought-in trunk. SignalWire runs its agent on
#: its own network and cannot, so this is Vapi today; a second engine that
#: grows the capability is added here and nowhere else.
BRIDGE_ENGINE = Provider.VAPI


@dataclass(frozen=True)
class BridgeResult:
    """What a bridge attempt actually achieved, in the caller's terms."""

    trunk: CarrierTrunk
    number: PhoneNumber
    #: True when this call created the trunk rather than reusing one.
    trunk_created: bool


# ------------------------------------------------------------- registration
def settings_row(db: Session, tenant_id: int) -> TenantSettings:
    """The organisation's settings row, created on first use.

    Registering with a carrier is often the first thing an organisation does,
    which is before anything else has caused the row to exist.
    """
    row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        row = TenantSettings(tenant_id=tenant_id)
        db.add(row)
        db.flush()
    return row


def registration_for(db: Session, tenant_id: int) -> Optional[NumberRegistration]:
    """The organisation's registered address and account holder, if set."""
    row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        return None
    address_id = (row.crazytel_address_id or "").strip()
    person_id = (row.crazytel_person_id or "").strip()
    if not address_id or not person_id:
        return None
    return NumberRegistration(address_id=address_id, person_id=person_id)


def require_registration(
    db: Session, tenant_id: int, provider: Provider
) -> Optional[NumberRegistration]:
    """The registration this carrier demands, or a reason it cannot proceed.

    Carriers that ask for nothing get ``None`` and are unaffected — the check
    is the adapter's own declaration, not a list of carrier names here.
    """
    if not number_engine(provider).requires_registration:
        return None

    registration = registration_for(db, tenant_id)
    if registration is None:
        raise ValidationError(
            "Australian numbers must be registered to a service address and an "
            "account holder before they can be bought. Add both under Settings "
            "→ Carrier. The address is given to emergency services, so it must "
            "be the real place the service is used."
        )
    return registration


# -------------------------------------------------------------------- trunk
def require_bridge_engine(db: Session, tenant_id: int, engine: Provider = BRIDGE_ENGINE):
    """The voice engine a carrier-trunk number will be dialled through.

    Checked *before* a number is bought. The carrier charges the moment it
    sells, and finding out afterwards that the organisation has no Vapi key
    would leave them paying for a number nothing can dial from.
    """
    try:
        voice = get_voice_provider(db, tenant_id, engine)
    except ProviderNotConfiguredError as exc:
        raise ProviderNotConfiguredError(
            f"Numbers from this carrier are dialled through {engine.value}. Add "
            f"your {engine.value} API key under Settings before buying one.",
            provider=engine.value,
        ) from exc
    if not hasattr(voice, "register_trunk"):
        raise ValidationError(f"{engine.value} cannot dial out over a carrier's own SIP trunk.")
    return voice


async def ensure_trunk(
    db: Session, *, tenant_id: int, provider: Provider, caller_id_number: str
) -> tuple[CarrierTrunk, bool]:
    """The organisation's trunk at this carrier, created once and reused.

    One trunk carries every number: creating one per DID would multiply the
    carrier's per-trunk charge and the secrets to look after, for no gain.
    """
    existing = db.execute(
        select(CarrierTrunk).where(
            CarrierTrunk.tenant_id == tenant_id, CarrierTrunk.provider == provider
        )
    ).scalars().first()
    if existing is not None:
        return existing, False

    carrier = get_number_provider(db, tenant_id, provider)
    if not hasattr(carrier, "create_trunk"):
        raise ValidationError(f"{provider.value} does not supply SIP trunks.")

    # Generated, not asked for: nobody types this, and the carrier will never
    # show it again — this row is the only copy.
    secret = generate_trunk_password()
    created = await carrier.create_trunk(
        caller_id_number=caller_id_number,
        description=f"Outcalling platform trunk (tenant {tenant_id})",
        password=secret,
    )

    trunk = CarrierTrunk(
        tenant_id=tenant_id,
        provider=provider,
        trunk_id=created.trunk_id,
        username=created.username,
        host=created.host,
        secret=encrypt_secret(secret),
        caller_id_number=created.caller_id_number,
        description=created.description,
        enabled=created.enabled,
    )
    db.add(trunk)
    db.flush()
    logger.info(
        "carrier_trunk_created tenant_id=%s provider=%s trunk=%s",
        tenant_id,
        provider.value,
        created.trunk_id,
    )
    return trunk, True


def _spec(trunk: CarrierTrunk) -> SipTrunk:
    return SipTrunk(
        trunk_id=trunk.trunk_id,
        username=trunk.username,
        host=trunk.host,
        caller_id_number=trunk.caller_id_number,
        enabled=trunk.enabled,
        description=trunk.description,
    )


# ------------------------------------------------------------------- bridge
async def bridge_number(
    db: Session, *, number: PhoneNumber, engine: Provider = BRIDGE_ENGINE
) -> BridgeResult:
    """Make a carrier-supplied number dialable by a voice engine.

    Idempotent in the way that matters: a number already bridged is returned
    unchanged rather than registered twice, because a second registration at
    the engine would leave an orphan the platform has no record of.
    """
    if number.voice_engine_number_id:
        trunk = db.get(CarrierTrunk, number.trunk_id) if number.trunk_id else None
        if trunk is None:
            raise ConflictError(
                "That number is registered with the voice engine but its trunk "
                "is missing from this platform. Release and re-add the number."
            )
        return BridgeResult(trunk=trunk, number=number, trunk_created=False)

    trunk, created = await ensure_trunk(
        db,
        tenant_id=number.tenant_id,
        provider=number.provider,
        caller_id_number=number.phone_number,
    )

    voice = get_voice_provider(db, number.tenant_id, engine)
    if not hasattr(voice, "register_trunk"):
        raise ValidationError(
            f"{engine.value} cannot dial out over a carrier's own SIP trunk."
        )

    if not trunk.voice_engine_credential_id:
        credential_id = await voice.register_trunk(
            _spec(trunk), secret=decrypt_secret(trunk.secret)
        )
        trunk.voice_engine = engine
        trunk.voice_engine_credential_id = credential_id
        db.flush()

    number_id = await voice.register_number(
        number.phone_number,
        credential_id=trunk.voice_engine_credential_id,
        name=number.friendly_name or number.phone_number,
    )
    number.trunk_id = trunk.id
    number.voice_engine_number_id = number_id
    db.flush()

    logger.info(
        "number_bridged tenant_id=%s number=%s engine=%s engine_number_id=%s",
        number.tenant_id,
        number.phone_number,
        engine.value,
        number_id,
    )
    return BridgeResult(trunk=trunk, number=number, trunk_created=created)


def ensure_vapi_server_secret(db: Session, settings_row: TenantSettings) -> str:
    """The secret Vapi presents on callbacks, generated on first need."""
    current = decrypt_secret(settings_row.vapi_server_secret)
    if current:
        return current
    generated = secrets.token_urlsafe(32)
    settings_row.vapi_server_secret = encrypt_secret(generated)
    db.flush()
    return generated


def signalling_addresses(carrier, trunk_host: str) -> list[str]:
    """Every public address the carrier may send an inbound call from.

    The trunk's own domain plus any signalling hosts the carrier documents.
    An engine that matches an incoming call by its source address needs the
    whole set: a carrier behind geographic DNS resolves its one domain to a
    different server depending on who asks, and sends calls from any of them.
    A host that does not resolve is skipped, not fatal — the others still
    make the trunk reachable.
    """
    hosts = [trunk_host, *getattr(carrier, "signalling_hosts", ())]
    addresses: list[str] = []
    for host in hosts:
        if not host:
            continue
        try:
            resolved = public_ipv4_addresses(host)
        except Exception as exc:  # noqa: BLE001 — one dead name must not block the rest
            logger.warning("carrier_signalling_host_unresolved host=%s error=%s", host, exc)
            continue
        addresses.extend(address for address in resolved if address not in addresses)
    return addresses


async def enable_inbound(db: Session, *, number: PhoneNumber, engine: Provider = BRIDGE_ENGINE) -> None:
    """Let the AI answer calls *to* a bridged number.

    Three parties have to agree, and they are told in dependency order: the
    engine's trunk learns the carrier's signalling addresses (so it can match
    the INVITE), the engine's number learns which assistant answers, and only
    then is the carrier told to send the calls. Done in the other order, a
    call could arrive at an engine that does not yet know what to do with it.
    """
    if not number.voice_engine_number_id or not number.trunk_id:
        raise ValidationError(
            "This number is not connected to a voice engine yet, so the AI cannot "
            "answer it. Connect it first."
        )
    trunk = db.get(CarrierTrunk, number.trunk_id)
    if trunk is None or not trunk.voice_engine_credential_id:
        raise ConflictError("The trunk this number uses is missing its engine registration.")

    settings_row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == number.tenant_id)
    ).scalar_one_or_none()
    assistant_id = inbound_assistant_id(db, number, settings_row)
    if not assistant_id:
        raise ValidationError(
            "Choose the call process this number answers with — on the number, or as "
            "the default under Settings — and make sure it is synced to Vapi."
        )

    voice = get_voice_provider(db, number.tenant_id, engine)
    carrier = get_number_provider(db, number.tenant_id, number.provider)
    if not hasattr(carrier, "route_to_uri"):
        raise ValidationError(f"{number.provider.value} cannot route a number to a voice engine.")

    await voice.enable_inbound(
        trunk.voice_engine_credential_id,
        outbound_host=trunk.host,
        inbound_ips=signalling_addresses(carrier, trunk.host),
    )
    await voice.set_number_assistant(number.voice_engine_number_id, assistant_id)
    report_url = callback_url("/api/v1/webhooks/vapi/report")
    if report_url and hasattr(voice, "set_number_server"):
        # Without a public address there is nowhere to report to; the call is
        # still answered, and the operator is already warned in Settings.
        await voice.set_number_server(
            number.voice_engine_number_id,
            url=report_url,
            secret=ensure_vapi_server_secret(db, settings_row),
        )
    await carrier.route_to_uri(
        number.phone_number,
        destination=voice.inbound_sip_destination(
            trunk.voice_engine_credential_id, number.phone_number
        ),
    )
    logger.info(
        "inbound_enabled number=%s engine=%s assistant=%s", number.phone_number, engine.value, assistant_id
    )


def inbound_assistant_id(
    db: Session, number: PhoneNumber, settings_row: Optional[TenantSettings]
) -> Optional[str]:
    """The Vapi assistant that answers this number.

    The number's own process, else the organisation's default process, else
    an assistant entered by hand before processes existed.
    """
    from app.services import processes as process_service

    process = process_service.resolve(db, number.tenant_id, process_id=number.process_id)
    if process is not None:
        return process.vapi_assistant_id
    return ((settings_row.vapi_assistant_id or "").strip() if settings_row else "") or None


async def repoint_inbound_assistants(db: Session, *, tenant_id: int) -> int:
    """Point every AI-answered bridged number at its current assistant.

    Run when the assistant behind a process changes or the default process
    does. A number that cannot be repointed is logged and left; one failure
    must not stop the rest.
    """
    from app.models.enums import NumberInboundPolicy

    numbers = db.execute(
        select(PhoneNumber).where(
            PhoneNumber.tenant_id == tenant_id,
            PhoneNumber.inbound_policy == NumberInboundPolicy.AI,
            PhoneNumber.voice_engine_number_id.isnot(None),
        )
    ).scalars().all()
    repointed = 0
    for number in numbers:
        try:
            await enable_inbound(db, number=number)
            repointed += 1
        except (ProviderError, ValidationError, ConflictError) as exc:
            logger.warning("inbound_repoint_failed number_id=%s reason=%s", number.id, exc)
    return repointed


async def unbridge_number(
    db: Session, *, number: PhoneNumber, engine: Provider = BRIDGE_ENGINE
) -> bool:
    """Detach a number from the voice engine, leaving it at the carrier.

    Called before a number is released, so the engine is not left holding a
    number that no longer exists. A failure here is logged and swallowed: the
    release itself must not be blocked by the engine's bookkeeping.
    """
    if not number.voice_engine_number_id:
        return False
    try:
        voice = get_voice_provider(db, number.tenant_id, engine)
        await voice.unregister_number(number.voice_engine_number_id)
    except ProviderError:
        logger.warning(
            "number_unbridge_failed number=%s engine_number_id=%s",
            number.phone_number,
            number.voice_engine_number_id,
        )
        return False
    finally:
        number.voice_engine_number_id = None
        number.trunk_id = None
        db.flush()
    return True

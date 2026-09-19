"""Phone-number inventory and rotation.

Replaces ``spam_protection_service.rotate_phone_number_if_needed``, which
carried three near-identical search-and-purchase blocks inline (Twilio,
SignalWire, Telnyx), decided whether to rotate from a score computed out of
constants, and reassigned a number using a variable captured from a branch that
may never have run (``new_db_num`` via ``locals()``).

What changed materially:

* Rotation is driven by :mod:`app.services.reputation`, which declines to score
  a number it has no evidence about. A number is never retired on a guess.
* Provider work goes through the :class:`NumberProvider` protocol, so there is
  one purchase path and one release path.
* Releasing the old number and provisioning a replacement are ordered so a
  failure cannot leave an agent with no caller ID: the replacement is secured
  **first**, and the old number is only released once it is in hand.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import ConflictError, NotFoundError, ProviderError, ValidationError
from app.core.phone import normalise_phone
from app.models.enums import (
    Attestation,
    HealthStatus,
    NumberAssignment,
    NumberInboundPolicy,
    NumberStatus,
    Provider,
    ReputationEventType,
    WebhookEvent,
)
from app.models.telephony import PhoneNumber
from app.models.tenancy import AuditLog, TenantSettings
from app.providers.base import (
    AvailableNumber,
    NumberRegistration,
    NumberSearch,
    PurchasedNumber,
)
from app.providers.registry import get_number_provider, number_engine
from app.services import carriers as carrier_service, events, reputation

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RotationOutcome:
    rotated: bool
    reason: str
    retired_number: Optional[str] = None
    replacement_number: Optional[str] = None
    score: Optional[int] = None


def inbound_voice_url() -> Optional[str]:
    from app.services.calls import callback_url

    return callback_url("/api/v1/webhooks/voice/inbound")


# ------------------------------------------------------------------ inventory
async def search(
    db: Session, *, tenant_id: int, provider: Provider, query: NumberSearch
) -> list[AvailableNumber]:
    return await get_number_provider(db, tenant_id, provider).search_numbers(query)


async def purchase(
    db: Session,
    *,
    tenant_id: int,
    provider: Provider,
    phone_number: str,
    assigned_to_user_id: Optional[int] = None,
    actor_user_id: Optional[int] = None,
    registration: Optional[NumberRegistration] = None,
) -> PhoneNumber:
    """Buy a number and record it against the tenant.

    The carrier purchase happens first and the row is written from what the
    carrier actually returned, so the inventory cannot contain a number the
    platform does not own.
    """
    parsed = normalise_phone(phone_number)
    if not parsed.is_valid or not parsed.e164:
        raise ValidationError("That is not a valid phone number.")

    existing = db.execute(
        select(PhoneNumber).where(PhoneNumber.phone_number == parsed.e164)
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("That number is already in the platform's inventory.")

    bought = await get_number_provider(db, tenant_id, provider).purchase_number(
        parsed.e164,
        voice_url=inbound_voice_url(),
        registration=registration,
    )
    record = _record_purchase(
        db,
        tenant_id=tenant_id,
        provider=provider,
        bought=bought,
        assigned_to_user_id=assigned_to_user_id,
    )
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action="NUMBER_PURCHASED",
        entity_id=str(record.id),
        detail={"phone_number": record.phone_number, "provider": provider.value},
    )
    db.flush()
    return record


def _record_purchase(
    db: Session,
    *,
    tenant_id: int,
    provider: Provider,
    bought: PurchasedNumber,
    assigned_to_user_id: Optional[int],
    is_spare: bool = False,
) -> PhoneNumber:
    record = PhoneNumber(
        tenant_id=tenant_id,
        provider=provider,
        provider_sid=bought.provider_sid or None,
        phone_number=bought.phone_number,
        friendly_name=bought.friendly_name,
        locality=bought.locality,
        region=bought.region,
        country=bought.country,
        capabilities=dict(bought.capabilities) if bought.capabilities else None,
        assigned_to_user_id=assigned_to_user_id,
        assignment_type=NumberAssignment.AGENT.value if assigned_to_user_id else None,
        status=NumberStatus.ACTIVE,
        is_spare=is_spare,
        # No score, no attestation: both are earned from evidence.
        health_score=None,
        health_status=HealthStatus.UNKNOWN,
        attestation=Attestation.UNKNOWN,
    )
    db.add(record)
    db.flush()
    return record


async def sync_inventory(db: Session, *, tenant_id: int, provider: Provider) -> int:
    """Reconcile the platform's record with what the carrier says we own.

    Numbers present at the carrier but missing locally are added; numbers we
    believe are active but the carrier no longer lists are marked released, so
    the dialer stops choosing a caller ID that no longer exists.
    """
    owned = await get_number_provider(db, tenant_id, provider).list_owned_numbers()
    seen: set[str] = set()
    changes = 0

    for item in owned:
        seen.add(item.phone_number)
        record = db.execute(
            select(PhoneNumber).where(PhoneNumber.phone_number == item.phone_number)
        ).scalar_one_or_none()
        if record is None:
            _record_purchase(
                db,
                tenant_id=tenant_id,
                provider=provider,
                bought=item,
                assigned_to_user_id=None,
            )
            changes += 1
            continue
        if record.tenant_id != tenant_id:
            # Allocated to a different organisation; not this tenant's to claim.
            continue
        if record.provider_sid != item.provider_sid and item.provider_sid:
            record.provider_sid = item.provider_sid
            changes += 1
        if record.status is not NumberStatus.ACTIVE:
            record.status = NumberStatus.ACTIVE
            record.released_at = None
            changes += 1

    stale = db.execute(
        select(PhoneNumber).where(
            PhoneNumber.tenant_id == tenant_id,
            PhoneNumber.provider == provider,
            PhoneNumber.status == NumberStatus.ACTIVE,
            PhoneNumber.phone_number.notin_(seen) if seen else True,
        )
    ).scalars().all()
    for record in stale:
        record.status = NumberStatus.RELEASED
        record.released_at = datetime.now(timezone.utc)
        record.assigned_to_user_id = None
        changes += 1

    db.flush()
    return changes


async def release(
    db: Session, *, number: PhoneNumber, actor_user_id: Optional[int] = None
) -> None:
    """Give a number back to the carrier and mark it released.

    The voice engine is detached first, so it is not left holding a number that
    no longer exists — a stale registration there would be selected as a caller
    ID and fail on every call.
    """
    if number.voice_engine_number_id:
        await carrier_service.unbridge_number(db, number=number)

    if number.provider_sid:
        await get_number_provider(
            db, number.tenant_id, number.provider
        ).release_number(number.provider_sid)
    else:
        logger.warning(
            "number_release_without_sid number_id=%s; marking released locally only",
            number.id,
        )
    number.status = NumberStatus.RELEASED
    number.released_at = datetime.now(timezone.utc)
    number.assigned_to_user_id = None
    number.health_status = HealthStatus.RETIRED
    _audit(
        db,
        tenant_id=number.tenant_id,
        actor_user_id=actor_user_id,
        action="NUMBER_RELEASED",
        entity_id=str(number.id),
        detail={"phone_number": number.phone_number},
    )
    db.flush()


async def refresh_attestation(db: Session, *, number: PhoneNumber) -> Optional[Attestation]:
    """Ask the carrier for the number's STIR/SHAKEN standing.

    Returns None when the carrier exposes no such lookup, leaving the stored
    attestation as unknown rather than assuming a level.
    """
    info = await get_number_provider(
        db, number.tenant_id, number.provider
    ).fetch_attestation(number.phone_number)
    if info is None:
        return None
    reputation.record_attestation(
        db, number=number, level=info.level, source=info.source, detail=dict(info.detail)
    )
    db.flush()
    return info.level


# ------------------------------------------------------------------- inbound
def set_inbound_policy(db: Session, *, number: PhoneNumber, policy: NumberInboundPolicy) -> None:
    """Decide what answers this number.

    The AI can answer only where something can run it: the carrier's own
    network (SignalWire), or a voice engine the number has been bridged to.
    A person needs someone to ring. Refused with the reason rather than saved
    and discovered on the first call.
    """
    if policy is NumberInboundPolicy.AI:
        can_host = number_engine(number.provider).hosts_inbound_agent
        if not can_host and not number.voice_engine_number_id:
            raise ValidationError(
                f"{number.provider.value} cannot run the AI agent on an inbound call, "
                "and this number is not connected to a voice engine. Use a SignalWire "
                "or Crazytel number for AI-answered inbound, or set this one to ring a person."
            )
    if policy is NumberInboundPolicy.PERSON and number.assigned_to_user_id is None:
        raise ValidationError(
            "Assign this number to a person first, so there is someone to ring."
        )
    number.inbound_policy = policy
    db.flush()


# ------------------------------------------------------------------- rotation
def rotation_policy(db: Session, tenant_id: int) -> tuple[bool, int]:
    row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        return True, 40
    return bool(row.auto_rotation_enabled), int(row.min_health_threshold or 40)


def should_rotate(db: Session, number: PhoneNumber) -> tuple[bool, str, Optional[int]]:
    """Decide whether a number has earned retirement.

    Declines to act on an unscored number: "we have no evidence" is not a
    reason to spend money replacing a working caller ID.
    """
    enabled, threshold = rotation_policy(db, number.tenant_id)
    if not enabled:
        return False, "Automatic rotation is switched off for this organisation.", None
    if number.status is not NumberStatus.ACTIVE:
        return False, "The number is not active.", None

    result = reputation.evaluate(db, number)
    if result.score is None:
        return False, result.reasons[0] if result.reasons else "Not enough data.", None
    if result.status is HealthStatus.FLAGGED:
        return True, reputation.describe(result), result.score
    if result.score < threshold:
        return True, reputation.describe(result), result.score
    return False, "The number is performing acceptably.", result.score


async def rotate(
    db: Session,
    *,
    number: PhoneNumber,
    actor_user_id: Optional[int] = None,
    force: bool = False,
) -> RotationOutcome:
    """Replace a caller ID, securing the replacement before releasing the old one.

    The previous implementation retired the number first and then attempted a
    purchase, so any failure in search or purchase left the agent with no
    caller ID at all and no record of what went wrong.
    """
    if not force:
        due, reason, score = should_rotate(db, number)
        if not due:
            return RotationOutcome(rotated=False, reason=reason, score=score)
    else:
        result = reputation.evaluate(db, number)
        reason, score = "Rotation requested by an administrator.", result.score

    replacement = _claim_spare(db, number)
    purchased_new = False

    if replacement is None:
        try:
            replacement = await _provision_replacement(db, number)
            purchased_new = True
        except ProviderError as exc:
            logger.error(
                "rotation_aborted number_id=%s reason=%s", number.id, exc.message
            )
            return RotationOutcome(
                rotated=False,
                reason=(
                    "A replacement number could not be obtained, so the current "
                    f"number was kept in service. {exc.message}"
                ),
                score=score,
            )

    replacement.assigned_to_user_id = number.assigned_to_user_id
    # The replacement is for whoever the retired number was for.
    replacement.assignment_type = number.assignment_type
    replacement.is_spare = False
    db.flush()

    retired_number = number.phone_number
    try:
        await release(db, number=number, actor_user_id=actor_user_id)
    except ProviderError as exc:
        # The replacement is already live; a failed release is an operational
        # cleanup task, not a reason to undo a successful rotation.
        logger.error("rotation_release_failed number_id=%s reason=%s", number.id, exc.message)
        number.status = NumberStatus.RETIRED
        number.assigned_to_user_id = None

    number.last_rotated_at = datetime.now(timezone.utc)
    number.replaced_by_id = replacement.id
    number.health_status = HealthStatus.RETIRED

    reputation.record_event(
        db,
        number=number,
        event_type=ReputationEventType.ROTATION,
        source=f"user:{actor_user_id}" if actor_user_id else "system",
        detail={
            "replacement": replacement.phone_number,
            "score": score,
            "reason": reason,
            "purchased_new": purchased_new,
        },
    )
    _audit(
        db,
        tenant_id=number.tenant_id,
        actor_user_id=actor_user_id,
        action="NUMBER_ROTATED",
        entity_id=str(number.id),
        detail={
            "retired_number": retired_number,
            "replacement_number": replacement.phone_number,
            "score": score,
            "reason": reason,
        },
    )
    db.flush()
    events.emit(
        db,
        tenant_id=number.tenant_id,
        event=WebhookEvent.NUMBER_ROTATED,
        data={
            "retired_number": retired_number,
            "replacement_number": replacement.phone_number,
            "replacement_number_id": replacement.id,
            "score": score,
            "reason": reason,
            "purchased_new": purchased_new,
            "automatic": actor_user_id is None,
        },
    )

    return RotationOutcome(
        rotated=True,
        reason=reason,
        retired_number=retired_number,
        replacement_number=replacement.phone_number,
        score=score,
    )


@dataclass(frozen=True)
class RotationPassResult:
    examined: int = 0
    rotated: int = 0
    #: Numbers that were due but whose organisation had reached its daily cap.
    capped: int = 0
    failed: int = 0


def rotations_today(db: Session, tenant_id: int) -> int:
    """Rotations this organisation has had in the last 24 hours, by anyone.

    Counted from the audit trail rather than a counter of our own: the trail
    already records every rotation, manual or automatic, and spend is spend
    whoever triggered it.
    """
    since = datetime.now(timezone.utc) - timedelta(days=1)
    return db.execute(
        select(func.count(AuditLog.id)).where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.action == "NUMBER_ROTATED",
            AuditLog.created_at >= since,
        )
    ).scalar_one()


async def run_rotation_pass(db: Session) -> RotationPassResult:
    """Retire every caller ID whose reputation has earned it.

    The policy (on/off, threshold) is each organisation's; the judgement is
    :func:`should_rotate`, the same one the manual endpoint uses, so automatic
    and manual rotation can never disagree about whether a number is due. The
    daily cap is checked per number so one pass cannot blow through it.
    """
    candidates = (
        db.execute(
            select(PhoneNumber)
            .outerjoin(TenantSettings, TenantSettings.tenant_id == PhoneNumber.tenant_id)
            .where(
                PhoneNumber.status == NumberStatus.ACTIVE,
                PhoneNumber.is_spare.is_(False),
                # No settings row means the default policy, which is on.
                or_(TenantSettings.id.is_(None), TenantSettings.auto_rotation_enabled.is_(True)),
            )
            .order_by(PhoneNumber.tenant_id, PhoneNumber.id)
        )
        .scalars()
        .all()
    )

    result = RotationPassResult(examined=len(candidates))
    rotated = capped = failed = 0
    cap = settings.rotation_max_per_tenant_per_day

    for number in candidates:
        due, _reason, _score = should_rotate(db, number)
        if not due:
            continue
        if rotations_today(db, number.tenant_id) >= cap:
            capped += 1
            logger.warning(
                "rotation_capped tenant_id=%s number_id=%s cap=%s", number.tenant_id, number.id, cap
            )
            continue
        try:
            outcome = await rotate(db, number=number, actor_user_id=None)
        except Exception:
            failed += 1
            logger.exception("rotation_pass_number_failed number_id=%s", number.id)
            continue
        if outcome.rotated:
            rotated += 1
            db.commit()

    return RotationPassResult(
        examined=result.examined, rotated=rotated, capped=capped, failed=failed
    )


def _claim_spare(db: Session, number: PhoneNumber) -> Optional[PhoneNumber]:
    """Prefer an unused number already in inventory over buying another."""
    return db.execute(
        select(PhoneNumber)
        .where(
            PhoneNumber.tenant_id == number.tenant_id,
            PhoneNumber.provider == number.provider,
            PhoneNumber.status == NumberStatus.ACTIVE,
            PhoneNumber.is_spare.is_(True),
            PhoneNumber.assigned_to_user_id.is_(None),
            PhoneNumber.id != number.id,
            # Match the region so local presence is preserved through rotation.
            PhoneNumber.country == number.country,
        )
        .order_by(PhoneNumber.id)
        .limit(1)
    ).scalar_one_or_none()


async def _provision_replacement(db: Session, number: PhoneNumber) -> PhoneNumber:
    """Buy a like-for-like replacement in the same country and area."""
    provider = get_number_provider(db, number.tenant_id, number.provider)
    country = number.country or "US"

    available = await provider.search_numbers(
        NumberSearch(country=country, limit=5, state=number.region)
    )
    if not available:
        raise ProviderError(
            f"No numbers are currently available in {country}.",
            provider=number.provider.value,
        )

    bought = await provider.purchase_number(
        available[0].phone_number,
        voice_url=inbound_voice_url(),
        # A rotation buys a real number from the same carrier as the one it is
        # retiring, so it faces the same registration requirement. Without this
        # the replacement is refused and the campaign loses its caller ID at the
        # moment reputation says it most needs a new one.
        registration=carrier_service.require_registration(
            db, number.tenant_id, number.provider
        ),
    )
    replacement = _record_purchase(
        db,
        tenant_id=number.tenant_id,
        provider=number.provider,
        bought=bought,
        assigned_to_user_id=None,
    )
    # And it has to be dialable, or the rotation has swapped a poor caller ID
    # for one that cannot place a call at all.
    if number_engine(number.provider).requires_bridge:
        await carrier_service.bridge_number(db, number=replacement)
    return replacement


def report_complaint(
    db: Session,
    *,
    number: PhoneNumber,
    actor_user_id: Optional[int],
    note: Optional[str] = None,
) -> None:
    """Record a spam complaint against a caller ID."""
    reputation.record_event(
        db,
        number=number,
        event_type=ReputationEventType.SPAM_COMPLAINT,
        source=f"user:{actor_user_id}" if actor_user_id else "system",
        detail={"note": note} if note else None,
    )
    reputation.evaluate(db, number)
    db.flush()


def _audit(
    db: Session,
    *,
    tenant_id: int,
    actor_user_id: Optional[int],
    action: str,
    entity_id: str,
    detail: dict,
) -> None:
    db.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=action,
            entity_type="phone_number",
            entity_id=entity_id,
            detail=detail,
        )
    )

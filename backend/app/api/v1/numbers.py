"""Phone-number inventory and caller-ID reputation.

Purchasing, assigning, releasing and rotating all spend money or change who can
be reached, so every mutating route requires at least supervisor, and releases
and rotations require admin. Previously any authenticated user could reassign
any number to any user and trigger a rotation that bought a replacement.
"""
from __future__ import annotations

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select

from app.core.deps import AdminScope, Scope, SupervisorScope
from app.core.errors import AppError, ConflictError, NotFoundError, ValidationError
from app.core.ratelimit import NUMBER_PURCHASE_PER_TENANT, limiter
from app.models.enums import NumberAssignment, NumberInboundPolicy, NumberStatus, Provider
from app.models.telephony import PhoneNumber
from app.models.tenancy import User
from app.providers.base import NumberSearch
from app.providers.registry import (
    configured_number_providers,
    get_number_provider,
    number_engine,
)
from app.schemas.common import Acknowledged, Page, PageParams
from app.schemas.models import (
    AssignNumberRequest,
    AvailableNumberOut,
    CarrierAddressRequest,
    CarrierCapabilitiesOut,
    CarrierPersonRequest,
    CarrierRegistrationOut,
    CarrierRegistrationSelect,
    ComplaintRequest,
    InboundPolicyRequest,
    NumberHealthOut,
    NumberOut,
    PurchaseNumberRequest,
    RotationResultOut,
)
from app.services import (
    processes as process_service,
    carriers as carrier_service,
    numbers as number_service,
    reputation,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/numbers", tags=["numbers"])


def _health(scope: Scope, number: PhoneNumber) -> NumberHealthOut:
    """Health is recomputed from evidence, not read from the cache columns."""
    result = reputation.evaluate(scope.db, number, persist=False)
    return NumberHealthOut(
        score=result.score,
        status=result.status,
        answer_rate=result.inputs.adjusted_answer_rate,
        scored_attempts=result.inputs.attempts,
        spam_complaints=result.inputs.spam_complaints,
        carrier_blocks=result.inputs.carrier_blocks,
        attestation=result.inputs.attestation,
        attestation_checked_at=number.attestation_checked_at,
        reasons=list(result.reasons),
    )


def _to_out(scope: Scope, number: PhoneNumber, *, with_health: bool = True) -> NumberOut:
    out = NumberOut.model_validate(number)
    out.bridged = bool(number.voice_engine_number_id)
    if with_health:
        out.health = _health(scope, number)
    return out


@router.get("/providers", response_model=list[Provider])
def list_providers(scope: Scope) -> list[Provider]:
    """Which number providers this organisation can actually use.

    The UI renders a tab per provider from this, so an operator is never shown
    a tab that can only return a configuration error. Carriers whose key belongs
    to the organisation appear only once that key is entered.
    """
    return configured_number_providers(scope.db, scope.tenant_id)


@router.get("/providers/{provider}/capabilities", response_model=CarrierCapabilitiesOut)
def provider_capabilities(provider: Provider, scope: Scope) -> CarrierCapabilitiesOut:
    """What this carrier can be asked, and what it needs first.

    Read from the adapter rather than a table here, so a carrier added later
    describes itself and this endpoint does not change.
    """
    engine = number_engine(provider)
    return CarrierCapabilitiesOut(
        provider=provider,
        search_filters=list(engine.search_filters),
        requires_registration=bool(engine.requires_registration),
        registered=carrier_service.registration_for(scope.db, scope.tenant_id)
        is not None,
        requires_bridge=bool(engine.requires_bridge),
        hosts_inbound_agent=bool(engine.hosts_inbound_agent),
        number_types=list(getattr(engine, "number_types", ())),
    )


@router.get("", response_model=Page[NumberOut])
def list_numbers(
    scope: Scope,
    params: Annotated[PageParams, Depends()],
    status_filter: Optional[NumberStatus] = Query(None, alias="status"),
    assigned_to_me: bool = False,
) -> Page[NumberOut]:
    query = scope.query(PhoneNumber)
    if status_filter is not None:
        query = query.where(PhoneNumber.status == status_filter)
    if assigned_to_me:
        query = query.where(PhoneNumber.assigned_to_user_id == scope.user_id)

    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = (
        scope.db.execute(
            query.order_by(PhoneNumber.id).offset(params.offset).limit(params.limit)
        )
        .scalars()
        .all()
    )
    return Page.of([_to_out(scope, row) for row in rows], total=total, params=params)


@router.get("/available", response_model=list[AvailableNumberOut])
async def search_available(
    scope: SupervisorScope,
    provider: Provider,
    country: Annotated[str, Query(min_length=2, max_length=2)] = "US",
    area_code: Optional[str] = Query(None, max_length=8),
    state: Optional[str] = Query(None, max_length=16),
    city: Optional[str] = Query(None, max_length=128),
    number_type: Optional[str] = Query(None, max_length=32),
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[AvailableNumberOut]:
    """Search a carrier's inventory.

    Every dimension is accepted here; which of them a given carrier honours is
    the carrier's own business and is published by the capabilities endpoint, so
    the interface never offers a filter that would be silently dropped.
    """
    found = await number_service.search(
        scope.db,
        tenant_id=scope.tenant_id,
        provider=provider,
        query=NumberSearch(
            country=country.upper(),
            area_code=area_code,
            state=state,
            city=city,
            number_type=number_type,
            limit=limit,
        ),
    )
    return [AvailableNumberOut.model_validate(item.__dict__) for item in found]


@router.post("", response_model=NumberOut, status_code=status.HTTP_201_CREATED)
async def purchase_number(
    data: PurchaseNumberRequest, scope: SupervisorScope
) -> NumberOut:
    """Buy a number. Spends money, so it is rate limited per tenant."""
    limiter.check("number_purchase", str(scope.tenant_id), NUMBER_PURCHASE_PER_TENANT)

    assigned_to = data.assign_to_user_id
    if assigned_to is not None:
        scope.get(User, assigned_to, label="User")

    needs_bridge = bool(number_engine(data.provider).requires_bridge)
    if needs_bridge:
        # Refused before money moves: the carrier charges on sale, and a number
        # with no engine to dial it from is money spent for nothing.
        carrier_service.require_bridge_engine(scope.db, scope.tenant_id)

    number = await number_service.purchase(
        scope.db,
        tenant_id=scope.tenant_id,
        provider=data.provider,
        phone_number=data.phone_number,
        assigned_to_user_id=assigned_to,
        actor_user_id=scope.user_id,
        # Carriers that demand a registered address and account holder are
        # refused here, before money moves, rather than by the carrier.
        registration=carrier_service.require_registration(
            scope.db, scope.tenant_id, data.provider
        ),
    )
    # The carrier has sold it. Record that now, before anything that can still
    # fail: a purchase that is rolled back here is a number the organisation
    # pays for and cannot see.
    scope.commit()

    # A number from a transport-only carrier cannot dial until the voice engine
    # has been taught to reach it. Done now rather than left as a second step an
    # operator has to know about — a number in the inventory that silently
    # cannot be called from is the worst of both states.
    issue = await _connect(scope, number) if needs_bridge else None
    out = _to_out(scope, number)
    out.connection_issue = issue
    return out


async def _connect(scope: Scope, number: PhoneNumber) -> Optional[str]:
    """Connect a bought number to the voice engine, keeping whatever succeeded.

    The step may create a trunk at the carrier and then fail at the engine.
    Rolling back would forget the trunk while the carrier still has it, and
    the next attempt would create a second one; so progress is committed and
    the failure is returned in words for the operator, who can retry.
    """
    try:
        await carrier_service.bridge_number(scope.db, number=number)
    except AppError as exc:
        logger.warning(
            "number_connect_failed tenant_id=%s number_id=%s code=%s message=%s",
            scope.tenant_id, number.id, exc.code, exc,
        )
        _commit_progress(scope)
        return str(exc)
    scope.commit()

    # Outbound is now possible. A number whose policy is "the AI answers" also
    # needs the carrier told to send its calls to the engine, and the engine
    # told which assistant answers — otherwise the policy reads as AI while the
    # carrier still plays a busy tone (found live: the default policy is AI,
    # and nothing had wired it).
    if (
        number.inbound_policy is NumberInboundPolicy.AI
        and not number_engine(number.provider).hosts_inbound_agent
    ):
        try:
            await carrier_service.enable_inbound(scope.db, number=number)
        except AppError as exc:
            logger.warning(
                "number_inbound_enable_failed tenant_id=%s number_id=%s code=%s message=%s",
                scope.tenant_id, number.id, exc.code, exc,
            )
            _commit_progress(scope)
            return f"Connected for outbound calls. Inbound is not enabled yet: {exc}"
        scope.commit()
    return None


def _commit_progress(scope: Scope) -> None:
    try:
        scope.commit()
    except Exception:  # noqa: BLE001 — a broken session is rolled back, not hidden
        scope.db.rollback()


@router.post("/{number_id}/connect", response_model=NumberOut)
async def connect_number(number_id: int, scope: SupervisorScope) -> NumberOut:
    """Retry connecting a bought number to the voice engine."""
    number = scope.get(PhoneNumber, number_id, label="Number")
    if number.status is not NumberStatus.ACTIVE:
        raise ConflictError("That number is not active.")
    if not number_engine(number.provider).requires_bridge:
        raise ValidationError("Numbers from this provider do not need connecting.")
    carrier_service.require_bridge_engine(scope.db, scope.tenant_id)
    issue = await _connect(scope, number)
    if issue:
        raise ConflictError(issue)
    return _to_out(scope, number)


@router.post("/sync", response_model=Acknowledged)
async def sync_inventory(scope: SupervisorScope, provider: Provider) -> Acknowledged:
    """Reconcile with the carrier.

    Numbers the carrier no longer lists are marked released, so the dialer
    stops selecting a caller ID that does not exist.
    """
    changed = await number_service.sync_inventory(
        scope.db, tenant_id=scope.tenant_id, provider=provider
    )
    scope.commit()
    return Acknowledged(
        message=f"{changed} number{'s' if changed != 1 else ''} updated from {provider.value}."
        if changed
        else "Inventory already matches the carrier."
    )


@router.post("/{number_id}/assign", response_model=NumberOut)
def assign_number(
    number_id: int, data: AssignNumberRequest, scope: SupervisorScope
) -> NumberOut:
    """Assign a number to an agent, or unassign it.

    Both the number and the target user must belong to the caller's
    organisation — the previous endpoint checked neither.
    """
    number = scope.get(PhoneNumber, number_id, label="Number")
    if number.status is not NumberStatus.ACTIVE:
        raise ConflictError("That number is not active.")

    if data.user_id is not None:
        target = scope.get(User, data.user_id, label="User")
        number.assigned_to_user_id = target.id
        number.assignment_type = NumberAssignment.AGENT.value
        number.is_spare = False
    elif data.assignment is NumberAssignment.AI:
        number.assigned_to_user_id = None
        number.assignment_type = NumberAssignment.AI.value
        number.is_spare = False
    else:
        number.assigned_to_user_id = None
        number.assignment_type = None

    scope.commit()
    return _to_out(scope, number)


@router.post("/{number_id}/inbound", response_model=NumberOut)
async def set_inbound_policy(
    number_id: int, data: InboundPolicyRequest, scope: SupervisorScope
) -> NumberOut:
    """Decide what answers this number: the AI agent, a person, or nothing.

    A number the AI answers through a bridged trunk (a Crazytel DID on Vapi)
    also needs the engine and carrier told, which happens here so the policy
    and the wiring cannot disagree.
    """
    number = scope.get(PhoneNumber, number_id, label="Number")
    if data.process_id is not None:
        process_service.get(scope.db, scope.tenant_id, data.process_id)
    number_service.set_inbound_policy(scope.db, number=number, policy=data.policy)
    number.process_id = data.process_id if data.policy is NumberInboundPolicy.AI else None
    if (
        data.policy is NumberInboundPolicy.AI
        and number.voice_engine_number_id
        and not number_engine(number.provider).hosts_inbound_agent
    ):
        await carrier_service.enable_inbound(scope.db, number=number)
    scope.commit()
    return _to_out(scope, number)


@router.post("/{number_id}/spare", response_model=NumberOut)
def toggle_spare(number_id: int, scope: SupervisorScope, is_spare: bool = True) -> NumberOut:
    """Hold a number in reserve for rotation, or return it to service."""
    number = scope.get(PhoneNumber, number_id, label="Number")
    number.is_spare = is_spare
    if is_spare:
        number.assigned_to_user_id = None
        number.assignment_type = None
    scope.commit()
    return _to_out(scope, number)


@router.post("/{number_id}/complaint", response_model=NumberOut)
def report_complaint(
    number_id: int, data: ComplaintRequest, scope: Scope
) -> NumberOut:
    """Record that a recipient reported this caller ID as spam."""
    number = scope.get(PhoneNumber, number_id, label="Number")
    number_service.report_complaint(
        scope.db, number=number, actor_user_id=scope.user_id, note=data.note
    )
    scope.commit()
    return _to_out(scope, number)


@router.post("/{number_id}/attestation", response_model=NumberOut)
async def refresh_attestation(number_id: int, scope: SupervisorScope) -> NumberOut:
    """Ask the carrier for this number's STIR/SHAKEN standing."""
    number = scope.get(PhoneNumber, number_id, label="Number")
    level = await number_service.refresh_attestation(scope.db, number=number)
    scope.commit()
    if level is None:
        logger.info(
            "attestation_unavailable provider=%s number_id=%s",
            number.provider.value,
            number.id,
        )
    return _to_out(scope, number)


@router.post("/{number_id}/rotate", response_model=RotationResultOut)
async def rotate_number(
    number_id: int, scope: AdminScope, force: bool = False
) -> RotationResultOut:
    """Replace a caller ID.

    Without ``force`` this declines when the number has no evidence against it:
    "we have not measured this number" is not a reason to spend money replacing
    a working caller ID.
    """
    number = scope.get(PhoneNumber, number_id, label="Number")
    outcome = await number_service.rotate(
        scope.db, number=number, actor_user_id=scope.user_id, force=force
    )
    scope.commit()
    return RotationResultOut(**outcome.__dict__)


@router.delete("/{number_id}", response_model=Acknowledged)
async def release_number(number_id: int, scope: AdminScope) -> Acknowledged:
    """Give a number back to the carrier.

    Refused while the number is somebody's assigned caller ID, so releasing it
    cannot silently stop an agent being able to call.
    """
    number = scope.get(PhoneNumber, number_id, label="Number")
    if number.assigned_to_user_id is not None:
        raise ConflictError(
            "That number is assigned to an agent. Unassign it before releasing."
        )

    await number_service.release(scope.db, number=number, actor_user_id=scope.user_id)
    scope.commit()
    return Acknowledged(message=f"{number.phone_number} released back to the carrier.")


# ============================================== carrier account registration
#
# Australian numbers must be registered to a service address and an account
# holder before they can be bought: the address is what emergency services are
# given. These routes are how an organisation provides them once, so buying a
# number afterwards is a single click rather than a carrier rejection.
#
# Only identifiers are stored on this platform. The personal data itself stays
# at the carrier, which is where the regulator expects it to be held and means
# a breach here exposes references, not people.
registration_router = APIRouter(prefix="/carriers", tags=["carriers"])


@registration_router.get("/{provider}/registration", response_model=CarrierRegistrationOut)
async def get_registration(provider: Provider, scope: AdminScope) -> CarrierRegistrationOut:
    """What this organisation has registered with the carrier."""
    carrier = get_number_provider(scope.db, scope.tenant_id, provider)
    if not hasattr(carrier, "list_addresses"):
        raise ValidationError(f"{provider.value} does not require registration.")

    # Read each choice as stored, not through the "complete registration"
    # gate: an address chosen without a holder yet must still show as chosen,
    # or the screen tells the operator their choice did not take.
    row = carrier_service.settings_row(scope.db, scope.tenant_id)
    return CarrierRegistrationOut(
        address_id=(row.crazytel_address_id or "").strip() or None,
        person_id=(row.crazytel_person_id or "").strip() or None,
        addresses=await carrier.list_addresses(),
        owners=await carrier.list_owners(),
    )


@registration_router.post(
    "/{provider}/addresses", response_model=CarrierRegistrationOut, status_code=status.HTTP_201_CREATED
)
async def add_address(
    provider: Provider, data: CarrierAddressRequest, scope: AdminScope
) -> CarrierRegistrationOut:
    """Register a service address with the carrier.

    Exactly what was entered is sent; nothing is inferred. This address is given
    to emergency services, and a guessed street or suburb is worse than a
    missing one.
    """
    carrier = get_number_provider(scope.db, scope.tenant_id, provider)
    address_id = await carrier.create_address(data.model_dump(exclude_none=True))

    row = carrier_service.settings_row(scope.db, scope.tenant_id)
    # Selected as soon as it is created: an address nobody selected is an
    # address that cannot be used, and there is no second step worth inventing.
    row.crazytel_address_id = address_id
    scope.commit()
    logger.info(
        "carrier_address_registered tenant_id=%s provider=%s",
        scope.tenant_id,
        provider.value,
    )
    return await get_registration(provider, scope)


@registration_router.post(
    "/{provider}/owners", response_model=CarrierRegistrationOut, status_code=status.HTTP_201_CREATED
)
async def add_owner(
    provider: Provider, data: CarrierPersonRequest, scope: AdminScope
) -> CarrierRegistrationOut:
    """Register the account holder numbers are bought against."""
    carrier = get_number_provider(scope.db, scope.tenant_id, provider)
    person_id = await carrier.create_person(data.model_dump(exclude_none=True))

    row = carrier_service.settings_row(scope.db, scope.tenant_id)
    row.crazytel_person_id = person_id
    scope.commit()
    logger.info(
        "carrier_owner_registered tenant_id=%s provider=%s",
        scope.tenant_id,
        provider.value,
    )
    return await get_registration(provider, scope)


@registration_router.put("/{provider}/registration", response_model=CarrierRegistrationOut)
async def select_registration(
    provider: Provider, data: CarrierRegistrationSelect, scope: AdminScope
) -> CarrierRegistrationOut:
    """Choose which registered address and holder new numbers are bought against.

    Checked against what the carrier actually holds, so a stale identifier
    cannot be selected and then fail at purchase time.
    """
    carrier = get_number_provider(scope.db, scope.tenant_id, provider)
    row = carrier_service.settings_row(scope.db, scope.tenant_id)

    if data.address_id is not None:
        known = {str(item.get("id")) for item in await carrier.list_addresses()}
        if data.address_id not in known:
            raise ValidationError("That address is not registered with the carrier.")
        row.crazytel_address_id = data.address_id
    if data.person_id is not None:
        known = {str(item.get("id")) for item in await carrier.list_owners()}
        if data.person_id not in known:
            raise ValidationError("That account holder is not registered with the carrier.")
        row.crazytel_person_id = data.person_id

    scope.commit()
    return await get_registration(provider, scope)


@registration_router.get("/{provider}/states", response_model=list[str])
async def list_states(
    provider: Provider,
    scope: SupervisorScope,
    country: Annotated[str, Query(min_length=2, max_length=2)] = "AU",
) -> list[str]:
    """States the carrier currently has inventory in.

    Derived from what is actually for sale rather than from a list of states
    held here, which would offer a region the carrier has no numbers in.
    """
    carrier = get_number_provider(scope.db, scope.tenant_id, provider)
    if not hasattr(carrier, "list_states"):
        return []
    return await carrier.list_states(country.upper())


@registration_router.get("/{provider}/balance", response_model=Optional[float])
async def carrier_balance(provider: Provider, scope: AdminScope) -> Optional[float]:
    """The organisation's credit at the carrier.

    Numbers carry a setup and monthly fee the carrier debits directly, so a
    purchase can fail for lack of carrier credit even when this platform's own
    wallet is healthy.
    """
    carrier = get_number_provider(scope.db, scope.tenant_id, provider)
    if not hasattr(carrier, "balance"):
        return None
    return await carrier.balance()

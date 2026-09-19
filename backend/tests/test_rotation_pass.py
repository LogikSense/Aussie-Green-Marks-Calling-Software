"""Automatic caller-ID rotation.

The settings existed and nothing read them: ``auto_rotation_enabled`` and
``min_health_threshold`` were honoured only when an administrator pressed
"Rotate if needed". What matters here is that the automatic pass uses the same
judgement as that button — the two can never disagree about whether a number
is due — and that it cannot spend more than the organisation allowed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.models import AuditLog, NumberStatus, PhoneNumber, Provider, Role, TenantSettings
from app.services import numbers as number_service


@pytest.fixture
def tenant(db, tenant_factory, user_factory):
    tenant = tenant_factory()
    user_factory(tenant, Role.ADMIN)
    return tenant


def _number(db, tenant, e164, *, spare=False) -> PhoneNumber:
    number = PhoneNumber(
        tenant_id=tenant.id,
        provider=Provider.SIGNALWIRE,
        phone_number=e164,
        country="AU",
        status=NumberStatus.ACTIVE,
        is_spare=spare,
    )
    db.add(number)
    db.flush()
    return number


@pytest.fixture
def judgement(monkeypatch):
    """Control which numbers are 'due' without building call history: the
    judgement itself has its own tests in the reputation suite."""
    due: set[str] = set()
    monkeypatch.setattr(
        number_service,
        "should_rotate",
        lambda db, number: (number.phone_number in due, "stubbed", 10),
    )
    return due


@pytest.fixture
def rotations(monkeypatch, db):
    """Replace the money-spending part with a record of what would have been
    rotated, writing the same audit row the real one does so the cap sees it."""
    done: list[str] = []

    async def _rotate(db_, *, number, actor_user_id=None, force=False):
        done.append(number.phone_number)
        db_.add(
            AuditLog(
                tenant_id=number.tenant_id,
                actor_user_id=actor_user_id,
                action="NUMBER_ROTATED",
                entity_type="phone_number",
                entity_id=str(number.id),
                detail={},
            )
        )
        db_.flush()
        return number_service.RotationOutcome(rotated=True, reason="stubbed", score=10)

    monkeypatch.setattr(number_service, "rotate", _rotate)
    monkeypatch.setattr(db, "commit", lambda: None)  # keep the test transaction
    return done


@pytest.mark.asyncio
async def test_a_number_that_has_earned_retirement_is_rotated_without_anyone_asking(
    db, tenant, judgement, rotations
):
    _number(db, tenant, "+61283193000")
    judgement.add("+61283193000")

    outcome = await number_service.run_rotation_pass(db)

    assert outcome.rotated == 1
    assert rotations == ["+61283193000"]


@pytest.mark.asyncio
async def test_a_healthy_number_is_left_alone(db, tenant, judgement, rotations):
    _number(db, tenant, "+61283193000")

    outcome = await number_service.run_rotation_pass(db)

    assert outcome.examined == 1
    assert outcome.rotated == 0
    assert rotations == []


@pytest.mark.asyncio
async def test_the_daily_cap_bounds_the_spend(db, tenant, judgement, rotations, monkeypatch):
    """Every rotation buys a number. A bad threshold must not be able to
    replace an organisation's whole inventory overnight."""
    monkeypatch.setattr(settings, "rotation_max_per_tenant_per_day", 2)
    for suffix in range(4):
        _number(db, tenant, f"+6128319300{suffix}")
        judgement.add(f"+6128319300{suffix}")

    outcome = await number_service.run_rotation_pass(db)

    assert outcome.rotated == 2
    assert outcome.capped == 2
    assert len(rotations) == 2


@pytest.mark.asyncio
async def test_manual_rotations_count_against_the_same_cap(
    db, tenant, judgement, rotations, monkeypatch
):
    """Spend is spend, whoever triggered it."""
    monkeypatch.setattr(settings, "rotation_max_per_tenant_per_day", 1)
    number = _number(db, tenant, "+61283193000")
    judgement.add("+61283193000")
    db.add(
        AuditLog(
            tenant_id=tenant.id, actor_user_id=None, action="NUMBER_ROTATED",
            entity_type="phone_number", entity_id="0", detail={},
        )
    )
    db.flush()

    outcome = await number_service.run_rotation_pass(db)

    assert outcome.capped == 1 and outcome.rotated == 0


@pytest.mark.asyncio
async def test_yesterdays_rotations_do_not_count(db, tenant, judgement, rotations):
    _number(db, tenant, "+61283193000")
    judgement.add("+61283193000")
    old = AuditLog(
        tenant_id=tenant.id, actor_user_id=None, action="NUMBER_ROTATED",
        entity_type="phone_number", entity_id="0", detail={},
    )
    db.add(old)
    db.flush()
    old.created_at = datetime.now(timezone.utc) - timedelta(days=2)
    db.flush()

    outcome = await number_service.run_rotation_pass(db)
    assert outcome.rotated == 1


@pytest.mark.asyncio
async def test_an_organisation_that_switched_rotation_off_is_not_touched(
    db, tenant, judgement, rotations
):
    db.add(TenantSettings(tenant_id=tenant.id, auto_rotation_enabled=False))
    _number(db, tenant, "+61283193000")
    judgement.add("+61283193000")
    db.flush()

    outcome = await number_service.run_rotation_pass(db)

    assert outcome.examined == 0
    assert rotations == []


@pytest.mark.asyncio
async def test_spares_are_not_scored(db, tenant, judgement, rotations):
    _number(db, tenant, "+61283193000", spare=True)
    judgement.add("+61283193000")

    outcome = await number_service.run_rotation_pass(db)
    assert outcome.examined == 0


@pytest.mark.asyncio
async def test_one_failure_does_not_stop_the_pass(db, tenant, judgement, rotations, monkeypatch):
    first = _number(db, tenant, "+61283193000")
    second = _number(db, tenant, "+61283193001")
    judgement.update({first.phone_number, second.phone_number})

    original = number_service.rotate

    async def _flaky(db_, *, number, **kwargs):
        if number.phone_number == first.phone_number:
            raise RuntimeError("carrier hiccup")
        return await original(db_, number=number, **kwargs)

    monkeypatch.setattr(number_service, "rotate", _flaky)

    outcome = await number_service.run_rotation_pass(db)

    assert outcome.failed == 1
    assert outcome.rotated == 1

"""Wallet metering.

SCL-03: the balance was a float mutated in Python (`wallet.balance -= cost`)
with no lock, so concurrent dialling read a stale value; the charge was taken
at dial time and never reconciled; and a flat rate applied whether the call
rang out in two seconds or ran twelve minutes.

Taking payment is out of scope. What is asserted here is that usage metering is
exact, concurrency-safe, idempotent, and never bills for a call that did not
connect.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.core.errors import PaymentRequiredError
from app.models import (
    Call,
    CallOutcome,
    CallStatus,
    Provider,
    Role,
    Transaction,
    TransactionStatus,
    Wallet,
)
from app.services import billing


@pytest.fixture
def wallet_setup(db, tenant_factory, user_factory):
    tenant = tenant_factory()
    user = user_factory(tenant, Role.ADMIN)
    wallet = billing.get_or_create_wallet(db, tenant_id=tenant.id, user_id=user.id)
    wallet.balance = Decimal("100.0000")
    db.flush()
    return tenant, user, wallet


def _call(db, tenant, user, *, provider_call_id="c-1") -> Call:
    call = Call(
        tenant_id=tenant.id,
        provider=Provider.SIGNALWIRE,
        provider_call_id=provider_call_id,
        to_number="+61406511984",
        status=CallStatus.QUEUED,
        initiated_by_user_id=user.id,
    )
    db.add(call)
    db.flush()
    return call


# ============================================================ exact arithmetic
def test_balances_are_decimal_not_float(db, wallet_setup):
    """Ten three-cent debits must leave exactly 99.70, not 99.69999999."""
    tenant, user, wallet = wallet_setup
    for _ in range(10):
        billing._apply_delta(db, wallet.id, Decimal("-0.03"))

    db.refresh(wallet)
    assert wallet.balance == Decimal("99.7000")
    assert isinstance(wallet.balance, Decimal)


def test_a_debit_cannot_take_a_balance_negative(db, wallet_setup):
    tenant, user, wallet = wallet_setup
    wallet.balance = Decimal("0.25")
    db.flush()

    with pytest.raises(PaymentRequiredError):
        billing._apply_delta(db, wallet.id, Decimal("-0.50"))

    db.refresh(wallet)
    assert wallet.balance == Decimal("0.2500"), "a refused debit must change nothing"


# ================================================================== authorising
def test_authorisation_holds_credit_before_the_provider_is_contacted(db, wallet_setup):
    tenant, user, wallet = wallet_setup
    call = _call(db, tenant, user)

    transaction = billing.authorise_call(db, call=call, user_id=user.id)
    db.refresh(wallet)

    assert transaction.status is TransactionStatus.PENDING
    assert wallet.balance == Decimal("99.5000")
    assert transaction.reference == f"call:{call.id}"


def test_authorisation_is_refused_without_credit(db, wallet_setup):
    tenant, user, wallet = wallet_setup
    wallet.balance = Decimal("0.10")
    db.flush()
    call = _call(db, tenant, user)

    with pytest.raises(PaymentRequiredError) as excinfo:
        billing.authorise_call(db, call=call, user_id=user.id)

    assert "Top up" in excinfo.value.message
    assert db.query(Transaction).count() == 0


def test_authorising_twice_holds_credit_once(db, wallet_setup):
    tenant, user, wallet = wallet_setup
    call = _call(db, tenant, user)

    billing.authorise_call(db, call=call, user_id=user.id)
    billing.authorise_call(db, call=call, user_id=user.id)

    db.refresh(wallet)
    assert wallet.balance == Decimal("99.5000")
    assert db.query(Transaction).count() == 1


# ==================================================================== pricing
@pytest.mark.parametrize(
    ("outcome", "duration", "expected"),
    [
        (CallOutcome.ANSWERED_HUMAN, 30, Decimal("0.5000")),   # part minute rounds up
        (CallOutcome.ANSWERED_HUMAN, 60, Decimal("0.5000")),
        (CallOutcome.ANSWERED_HUMAN, 61, Decimal("1.0000")),   # into the second minute
        (CallOutcome.VOICEMAIL, 20, Decimal("0.5000")),
        (CallOutcome.CONNECTED, 125, Decimal("1.5000")),
        # Never reached the recipient: the tenant is not charged.
        (CallOutcome.NO_ANSWER, 0, Decimal("0.0000")),
        (CallOutcome.BUSY, 0, Decimal("0.0000")),
        (CallOutcome.PROVIDER_ERROR, 0, Decimal("0.0000")),
        (CallOutcome.CARRIER_BLOCKED, 0, Decimal("0.0000")),
        (None, None, Decimal("0.0000")),
    ],
)
def test_price_tracks_real_connected_time(outcome, duration, expected):
    assert billing.price_call(outcome=outcome, duration_seconds=duration) == expected


# ================================================================== settling
def test_settlement_returns_the_unused_hold_for_a_short_call(db, wallet_setup):
    tenant, user, wallet = wallet_setup
    call = _call(db, tenant, user)
    billing.authorise_call(db, call=call, user_id=user.id)

    call.outcome = CallOutcome.ANSWERED_HUMAN
    call.duration_seconds = 30
    transaction = billing.settle_call(db, call=call)

    db.refresh(wallet)
    assert transaction.status is TransactionStatus.COMPLETED
    assert transaction.amount == Decimal("-0.5000")
    assert wallet.balance == Decimal("99.5000")
    assert call.cost_credits == Decimal("0.5000")


def test_a_long_call_costs_more_than_the_hold(db, wallet_setup):
    """The defect: a twelve-minute call cost the same as a two-second ring-out."""
    tenant, user, wallet = wallet_setup
    call = _call(db, tenant, user)
    billing.authorise_call(db, call=call, user_id=user.id)

    call.outcome = CallOutcome.ANSWERED_HUMAN
    call.duration_seconds = 12 * 60
    billing.settle_call(db, call=call)

    db.refresh(wallet)
    assert call.cost_credits == Decimal("6.0000")
    assert wallet.balance == Decimal("94.0000")


def test_an_unanswered_call_is_refunded_in_full(db, wallet_setup):
    tenant, user, wallet = wallet_setup
    call = _call(db, tenant, user)
    billing.authorise_call(db, call=call, user_id=user.id)

    call.outcome = CallOutcome.NO_ANSWER
    call.duration_seconds = 0
    transaction = billing.settle_call(db, call=call)

    db.refresh(wallet)
    assert wallet.balance == Decimal("100.0000")
    assert transaction.status is TransactionStatus.REVERSED
    assert "not charged" in transaction.description


def test_settling_twice_charges_once(db, wallet_setup):
    """Providers redeliver end-of-call webhooks; billing must be idempotent."""
    tenant, user, wallet = wallet_setup
    call = _call(db, tenant, user)
    billing.authorise_call(db, call=call, user_id=user.id)
    call.outcome = CallOutcome.ANSWERED_HUMAN
    call.duration_seconds = 120

    billing.settle_call(db, call=call)
    balance_after_first = db.get(Wallet, wallet.id).balance

    for _ in range(4):
        billing.settle_call(db, call=call)

    db.refresh(wallet)
    assert wallet.balance == balance_after_first
    assert db.query(Transaction).count() == 1


def test_a_call_that_never_reached_the_provider_releases_its_hold(db, wallet_setup):
    tenant, user, wallet = wallet_setup
    call = _call(db, tenant, user)
    billing.authorise_call(db, call=call, user_id=user.id)

    billing.release_authorisation(db, call=call, reason="provider refused the call")

    db.refresh(wallet)
    assert wallet.balance == Decimal("100.0000")
    assert call.cost_credits == Decimal("0.0000")


def test_the_ledger_rejects_a_duplicate_reference(db, wallet_setup):
    """The database constraint behind idempotent billing."""
    from sqlalchemy.exc import IntegrityError

    tenant, user, wallet = wallet_setup
    for _ in range(2):
        db.add(
            Transaction(
                tenant_id=tenant.id,
                wallet_id=wallet.id,
                user_id=user.id,
                amount=Decimal("-0.5"),
                type="usage",
                reference="call:999",
            )
        )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


# ================================================================ concurrency
def test_concurrent_debits_cannot_oversell_a_balance(tmp_path):
    """The original race: two requests read the same balance and both debited it.

    Runs against a real file-backed database with independent sessions, because
    the defect only appears when two connections interleave.
    """
    from app.db.base import Base
    from app.models import Tenant, TenantStatus, User

    url = f"sqlite:///{tmp_path/'billing.sqlite3'}"
    engine = create_engine(url, future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)

    with Session() as setup:
        tenant = Tenant(name="Alpha", slug="alpha", status=TenantStatus.ACTIVE)
        setup.add(tenant)
        setup.flush()
        user = User(
            tenant_id=tenant.id, email="a@example.com", password_hash="x", role=Role.ADMIN
        )
        setup.add(user)
        setup.flush()
        wallet = Wallet(
            tenant_id=tenant.id, user_id=user.id, balance=Decimal("5.0000")
        )
        setup.add(wallet)
        setup.commit()
        wallet_id = wallet.id

    # Ten workers each try to take 1.00 from a balance of 5.00.
    def debit() -> bool:
        with Session() as session:
            try:
                billing._apply_delta(session, wallet_id, Decimal("-1.00"))
                session.commit()
                return True
            except Exception:
                session.rollback()
                return False

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda _: debit(), range(10)))

    with Session() as check:
        final = check.get(Wallet, wallet_id).balance

    assert final >= 0, "the balance must never go negative"
    assert final == Decimal("5.0000") - Decimal(sum(results)), (
        "the balance must equal the starting amount less exactly the debits that "
        "reported success"
    )
    engine.dispose()

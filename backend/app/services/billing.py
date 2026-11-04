"""Wallet and ledger operations.

Three defects are addressed here (SCL-03 in the audit):

* **Racy debits.** ``wallet.balance -= cost`` in Python read a stale balance
  under concurrency, so parallel dialling drove balances negative. Every
  movement is now a single conditional ``UPDATE`` guarded by the row's
  ``version``; if another writer got there first the statement matches no rows
  and the caller retries against the fresh value.
* **Charging before the call happened.** Cost was debited at dial time and
  never reconciled. A call is now *authorised* before dialling (a hold, so the
  balance cannot be spent twice) and *settled* when its real duration is known,
  with the difference returned.
* **Flat pricing regardless of duration.** A two-second ring-out and a twelve
  minute conversation both cost fifty cents. Settlement now prices on real
  connected time, with a minimum charge for a connected call and nothing at all
  for a call that never connected.

Taking payment is out of scope here; this module meters usage against a
balance, and does not create it.
"""
from __future__ import annotations

import logging
import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import ConflictError, PaymentRequiredError
from app.models.billing import Transaction, Wallet
from app.models.calling import Call
from app.models.enums import CallOutcome, TransactionStatus, TransactionType, WebhookEvent
from app.models.tenancy import TenantSettings
from app.services import events

logger = logging.getLogger(__name__)

CENTS = Decimal("0.0001")
MAX_CAS_ATTEMPTS = 5


def _q(value: Decimal | float | int) -> Decimal:
    return Decimal(str(value)).quantize(CENTS, rounding=ROUND_HALF_UP)


def call_reference(call_id: int) -> str:
    """Idempotency key for a call's usage charge.

    The ledger is unique on ``(wallet_id, reference)``, so a provider that
    delivers its end-of-call webhook three times — which they do — cannot bill
    the call three times.
    """
    return f"call:{call_id}"


# ------------------------------------------------------------------- pricing
def estimate_call_cost() -> Decimal:
    """What to hold before dialling.

    Deliberately the configured per-call rate rather than a guess at duration:
    holding too little lets a balance go negative mid-campaign, and holding too
    much blocks calls a tenant can afford.
    """
    return _q(settings.call_credit_cost)


def price_call(*, outcome: Optional[CallOutcome], duration_seconds: Optional[int]) -> Decimal:
    """What the call actually costs, once it has ended.

    A call that never reached the recipient costs nothing: the platform should
    not bill a tenant for a carrier failure or an unanswered ring.
    """
    if outcome is None or not outcome.is_connected:
        return Decimal("0.0000")

    seconds = max(int(duration_seconds or 0), 0)
    if seconds <= 0:
        return Decimal("0.0000")

    minutes = max(1, math.ceil(seconds / 60))
    return _q(Decimal(str(settings.call_credit_cost)) * minutes)


# -------------------------------------------------------------------- wallet
def get_or_create_wallet(db: Session, *, tenant_id: int, user_id: int) -> Wallet:
    wallet = db.execute(
        select(Wallet).where(Wallet.tenant_id == tenant_id, Wallet.user_id == user_id)
    ).scalar_one_or_none()
    if wallet is not None:
        return wallet

    wallet = Wallet(tenant_id=tenant_id, user_id=user_id, balance=Decimal("0"))
    db.add(wallet)
    try:
        db.flush()
    except IntegrityError:
        # Two concurrent first requests for the same user; the other won.
        db.rollback()
        wallet = db.execute(
            select(Wallet).where(Wallet.tenant_id == tenant_id, Wallet.user_id == user_id)
        ).scalar_one()
    return wallet


def _notify_if_low(db: Session, wallet: Wallet, *, before: Decimal, after: Decimal) -> None:
    """Raise ``wallet.low`` once, when the balance crosses the threshold.

    Crossing, not "is below": a balance that sits under the line for a week of
    calls would otherwise raise the event on every one of them. Topping back
    up re-arms it by construction.
    """
    row = db.execute(
        select(TenantSettings.low_balance_threshold).where(
            TenantSettings.tenant_id == wallet.tenant_id
        )
    ).scalar_one_or_none()
    threshold = _q(row) if row is not None else Decimal("0")
    if threshold <= 0 or not (before > threshold >= after):
        return
    events.emit(
        db,
        tenant_id=wallet.tenant_id,
        event=WebhookEvent.WALLET_LOW,
        data={
            "wallet_id": wallet.id,
            "balance": str(after),
            "threshold": str(threshold),
            "currency": wallet.currency,
        },
    )


def _apply_delta(db: Session, wallet_id: int, delta: Decimal) -> Decimal:
    """Move a balance by ``delta``, refusing to go negative.

    Compare-and-set on ``version``: concurrent writers do not interleave, and a
    lost race is retried against the current value rather than overwriting it.
    """
    for _ in range(MAX_CAS_ATTEMPTS):
        wallet = db.execute(select(Wallet).where(Wallet.id == wallet_id)).scalar_one()
        current = _q(wallet.balance)
        new_balance = _q(current + delta)
        if new_balance < 0:
            raise PaymentRequiredError(
                f"Not enough credit. Balance is {current:.2f}; this call needs "
                f"{abs(delta):.2f}. Top up to continue calling."
            )

        result = db.execute(
            update(Wallet)
            .where(Wallet.id == wallet_id, Wallet.version == wallet.version)
            .values(balance=new_balance, version=Wallet.version + 1)
        )
        if result.rowcount == 1:
            db.expire(wallet)
            if delta < 0:
                _notify_if_low(db, wallet, before=current, after=new_balance)
            return new_balance
        db.expire(wallet)

    raise ConflictError(
        "The wallet is being updated by another request. Try again in a moment."
    )


# ------------------------------------------------------------------ lifecycle
def authorise_call(db: Session, *, call: Call, user_id: int) -> Optional[Transaction]:
    """Hold credit for a call about to be placed, when the wallet can cover it.

    A short balance does not stop the call. There is no way to add credit, so
    refusing here would make every new organisation unable to dial. The hold
    is skipped and the call is placed; settlement does nothing when no hold
    exists. The ledger still cannot go negative.
    """
    wallet = get_or_create_wallet(db, tenant_id=call.tenant_id, user_id=user_id)
    reference = call_reference(call.id)

    existing = db.execute(
        select(Transaction).where(
            Transaction.wallet_id == wallet.id, Transaction.reference == reference
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    amount = estimate_call_cost()
    if amount <= 0:
        return None
    try:
        balance_after = _apply_delta(db, wallet.id, -amount)
    except PaymentRequiredError:
        logger.info("call_authorisation_skipped call_id=%s reason=no_credit", call.id)
        return None

    transaction = Transaction(
        tenant_id=call.tenant_id,
        wallet_id=wallet.id,
        user_id=user_id,
        amount=-amount,
        balance_after=balance_after,
        type=TransactionType.USAGE,
        status=TransactionStatus.PENDING,
        description="Outbound call (authorised)",
        reference=reference,
        call_id=call.id,
    )
    db.add(transaction)
    db.flush()
    return transaction


def settle_call(db: Session, *, call: Call) -> Optional[Transaction]:
    """Reconcile the hold against what the call actually cost.

    Idempotent: a repeated webhook finds the transaction already completed and
    changes nothing.
    """
    reference = call_reference(call.id)
    transaction = db.execute(
        select(Transaction).where(
            Transaction.reference == reference, Transaction.call_id == call.id
        )
    ).scalar_one_or_none()
    if transaction is None:
        logger.info("settle_skipped call_id=%s reason=no_authorisation", call.id)
        return None
    if transaction.status is not TransactionStatus.PENDING:
        return transaction

    held = _q(-transaction.amount)
    final = price_call(outcome=call.outcome, duration_seconds=call.duration_seconds)
    delta = held - final  # positive: return the unused portion

    if delta != 0:
        balance_after = _apply_delta(db, transaction.wallet_id, delta)
        transaction.balance_after = balance_after

    transaction.amount = -final
    transaction.status = (
        TransactionStatus.COMPLETED if final > 0 else TransactionStatus.REVERSED
    )
    transaction.description = (
        f"Outbound call ({call.duration_seconds or 0}s)"
        if final > 0
        else "Outbound call (not connected, not charged)"
    )
    call.cost_credits = final
    db.flush()
    return transaction


def release_authorisation(db: Session, *, call: Call, reason: str) -> None:
    """Return the full hold when a call never got placed."""
    reference = call_reference(call.id)
    transaction = db.execute(
        select(Transaction).where(
            Transaction.reference == reference, Transaction.call_id == call.id
        )
    ).scalar_one_or_none()
    if transaction is None or transaction.status is not TransactionStatus.PENDING:
        return

    held = _q(-transaction.amount)
    if held > 0:
        transaction.balance_after = _apply_delta(db, transaction.wallet_id, held)
    transaction.amount = Decimal("0.0000")
    transaction.status = TransactionStatus.REVERSED
    transaction.description = f"Call not placed ({reason})"
    call.cost_credits = Decimal("0.0000")
    db.flush()


def available_balance(db: Session, *, tenant_id: int, user_id: int) -> Decimal:
    wallet = get_or_create_wallet(db, tenant_id=tenant_id, user_id=user_id)
    return _q(wallet.balance)


def has_credit_for_a_call(db: Session, *, tenant_id: int, user_id: int) -> bool:
    return available_balance(db, tenant_id=tenant_id, user_id=user_id) >= estimate_call_cost()

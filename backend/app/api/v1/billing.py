"""Wallet and usage ledger.

Read-only. There is no top-up endpoint: taking payment requires a payment
provider, and an endpoint that increments a balance without one is not billing.
The previous ``POST /billing/topup`` did exactly that while the UI claimed
payments were processed through Stripe.
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from app.core.config import settings
from app.core.deps import Scope
from app.models.billing import Transaction
from app.schemas.common import Page, PageParams
from app.schemas.models import TransactionOut, WalletOut
from app.services import billing as billing_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["billing"])


@router.get("/wallet", response_model=WalletOut)
def get_wallet(scope: Scope) -> WalletOut:
    """Current balance, with the real per-minute rate.

    The rate comes from configuration rather than being hardcoded in the UI,
    which previously displayed "$0.50 / call" regardless of what the server
    charged.
    """
    wallet = billing_service.get_or_create_wallet(
        scope.db, tenant_id=scope.tenant_id, user_id=scope.user_id
    )
    scope.commit()

    per_minute = Decimal(str(settings.call_credit_cost))
    return WalletOut(
        balance=wallet.balance,
        currency=wallet.currency,
        price_per_minute=per_minute,
        estimated_minutes_remaining=(
            int(wallet.balance / per_minute) if per_minute > 0 else None
        ),
    )


@router.get("/transactions", response_model=Page[TransactionOut])
def list_transactions(
    scope: Scope, params: Annotated[PageParams, Depends()]
) -> Page[TransactionOut]:
    """Usage history, paginated.

    The previous endpoint returned every transaction a user had ever made in a
    single unbounded query.
    """
    query = scope.query(Transaction).where(Transaction.user_id == scope.user_id)
    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = (
        scope.db.execute(
            query.order_by(Transaction.created_at.desc(), Transaction.id.desc())
            .offset(params.offset)
            .limit(params.limit)
        )
        .scalars()
        .all()
    )
    return Page.of(
        [TransactionOut.model_validate(row) for row in rows], total=total, params=params
    )

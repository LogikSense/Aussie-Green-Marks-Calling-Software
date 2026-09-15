"""Wallet and ledger.

Balances are ``Numeric``, never float, and every movement is written as a
transaction row. The wallet balance is a materialised total of the ledger, and
``version`` makes concurrent debits safe without table-level locking.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.enum_type import enum_column
from app.db.types import Money, UTCDateTime
from app.models.enums import TransactionStatus, TransactionType
from app.models.tenancy import Tenant, User


class Wallet(TimestampMixin, Base):
    __tablename__ = "wallets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_wallets_tenant_id_user_id"),
        CheckConstraint("balance >= 0", name="balance_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    balance: Mapped[Decimal] = mapped_column(
        Money, default=Decimal("0"), server_default="0", nullable=False
    )
    currency: Mapped[str] = mapped_column(
        String(3), default="AUD", server_default="AUD", nullable=False
    )
    #: Incremented on every balance change; used for compare-and-set updates.
    version: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    user: Mapped[User] = relationship()
    tenant: Mapped[Tenant] = relationship()


class Transaction(Base):
    """Immutable ledger entry. Positive credits, negative debits."""

    __tablename__ = "transactions"
    __table_args__ = (
        Index("ix_transactions_wallet_id_created_at", "wallet_id", "created_at"),
        Index("ix_transactions_tenant_id_created_at", "tenant_id", "created_at"),
        #: Guarantees a call is billed at most once even if a webhook is
        #: delivered repeatedly, which providers do by design.
        UniqueConstraint("wallet_id", "reference", name="uq_transactions_wallet_id_reference"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    wallet_id: Mapped[int] = mapped_column(
        ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amount: Mapped[Decimal] = mapped_column(Money, nullable=False)
    balance_after: Mapped[Optional[Decimal]] = mapped_column(Money, nullable=True)
    type: Mapped[TransactionType] = mapped_column(
        enum_column(TransactionType, length=32), nullable=False
    )
    status: Mapped[TransactionStatus] = mapped_column(
        enum_column(TransactionStatus, length=32),
        default=TransactionStatus.COMPLETED,
        server_default=TransactionStatus.COMPLETED.value,
        nullable=False,
    )
    description: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    #: Idempotency key. For usage this is ``call:<id>``; for a top-up it is the
    #: payment-provider reference once that integration exists.
    reference: Mapped[str] = mapped_column(String(128), nullable=False)
    call_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("calls.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, server_default=func.now(), nullable=False
    )

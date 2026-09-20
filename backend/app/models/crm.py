"""Contacts to call, and the suppression list that governs whether they may be."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.enum_type import enum_column
from app.db.types import JSONType, UTCDateTime
from app.models.enums import SuppressionReason
from app.models.tenancy import Tenant


class Customer(TimestampMixin, Base):
    """A contact the platform may call.

    ``external_id`` is unique *per tenant*, not globally: two organisations
    importing their own ``CUST-1`` must not collide, and a globally unique key
    would leak the existence of another tenant's records through conflicts.
    """

    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "external_id", name="uq_customers_tenant_id_external_id"),
        Index("ix_customers_tenant_id_status", "tenant_id", "status"),
        Index("ix_customers_tenant_id_phone_e164", "tenant_id", "phone_e164"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)

    first_name: Mapped[str] = mapped_column(String(255), default="", server_default="", nullable=False)
    last_name: Mapped[str] = mapped_column(String(255), default="", server_default="", nullable=False)

    #: Raw phone exactly as supplied by the source, kept for operator diagnosis.
    phone_raw: Mapped[str] = mapped_column(String(64), default="", server_default="", nullable=False)
    #: Normalised E.164. Null when the supplied value could not be parsed, which
    #: is what makes the lead un-dialable rather than dialling a malformed number.
    phone_e164: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    phone_country: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    phone_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)

    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    timezone: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    status: Mapped[str] = mapped_column(
        String(64), default="new", server_default="new", nullable=False
    )
    attributes: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)

    source: Mapped[str] = mapped_column(
        String(32), default="manual", server_default="manual", nullable=False
    )
    last_contacted_at: Mapped[Optional[datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )

    tenant: Mapped[Tenant] = relationship()

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class CustomerNote(TimestampMixin, Base):
    """Something a person wrote about a contact.

    Notes are *data about* the customer, never instruction to the agent: they
    are not passed into any prompt or context, because a note that reads
    "always offer the discount" must not become one. The author is kept so a
    note can be attributed and, by its author or an administrator, removed.
    """

    __tablename__ = "customer_notes"
    __table_args__ = (
        Index("ix_customer_notes_customer_id_created_at", "customer_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )
    author_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)

    customer: Mapped["Customer"] = relationship()


class Suppression(Base):
    """Numbers this tenant must not call.

    Consulted by the dialer before every attempt. Outbound calling regimes
    (Australian DNCR, US TCPA/DNC, UK TPS) all require an operator-controlled
    suppression list; without one the campaign engine cannot be run lawfully.
    """

    __tablename__ = "suppressions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "phone_e164", name="uq_suppressions_tenant_id_phone_e164"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    phone_e164: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    reason: Mapped[SuppressionReason] = mapped_column(
        enum_column(SuppressionReason, length=32),
        default=SuppressionReason.MANUAL,
        server_default=SuppressionReason.MANUAL.value,
        nullable=False,
    )
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, server_default=func.now(), nullable=False
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

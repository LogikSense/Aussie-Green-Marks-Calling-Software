"""Phone-number inventory, the reputation evidence trail, queues and supervision."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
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
from app.models.enums import (
    Attestation,
    HealthStatus,
    NumberInboundPolicy,
    NumberStatus,
    Provider,
    ReputationEventType,
    SupervisorMode,
    SupervisorSessionStatus,
    TransferStatus,
    TransferType,
)
from app.models.tenancy import Tenant, User


class PhoneNumber(TimestampMixin, Base):
    """A number owned by a tenant at one of the supported carriers.

    Health fields are a *cache* of what the reputation service computes from
    ``NumberReputationEvent`` rows; they are never authored by hand and are
    null-by-default until enough evidence exists to score the number.
    """

    __tablename__ = "phone_numbers"
    __table_args__ = (
        Index("ix_phone_numbers_tenant_id_status", "tenant_id", "status"),
        Index("ix_phone_numbers_tenant_id_assigned_to_user_id", "tenant_id", "assigned_to_user_id"),
        Index("ix_phone_numbers_tenant_id_provider_is_spare", "tenant_id", "provider", "is_spare"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[Provider] = mapped_column(
        enum_column(Provider, length=32), nullable=False
    )
    #: Carrier-side identifier (Twilio/SignalWire SID, Telnyx UUID). Required to
    #: release or reconfigure the number without a lookup round-trip.
    provider_sid: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)

    phone_number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True, index=True)
    friendly_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    locality: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    region: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    country: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    capabilities: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)

    #: The trunk this number dials out over, where the carrier supplies
    #: transport separately from the number (Crazytel). Null for carriers that
    #: place calls themselves.
    trunk_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("carrier_trunks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    #: The voice engine's own identifier for this number — Vapi's
    #: ``phoneNumberId``. Held per number rather than once per organisation so
    #: caller-ID rotation can actually choose between numbers on engines that
    #: address them by id.
    voice_engine_number_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    assigned_to_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    assignment_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    status: Mapped[NumberStatus] = mapped_column(
        enum_column(NumberStatus, length=32),
        default=NumberStatus.ACTIVE,
        server_default=NumberStatus.ACTIVE.value,
        nullable=False,
    )
    is_spare: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    #: What answers an inbound call on this number. See NumberInboundPolicy.
    inbound_policy: Mapped[NumberInboundPolicy] = mapped_column(
        enum_column(NumberInboundPolicy, length=16),
        default=NumberInboundPolicy.AI,
        server_default=NumberInboundPolicy.AI.value,
        nullable=False,
    )
    #: The process the AI runs when it answers this number. Null uses the
    #: organisation's default process.
    process_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("call_processes.id", ondelete="RESTRICT"), nullable=True
    )

    # --- derived reputation cache (see app.services.reputation) --------------
    health_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    health_status: Mapped[HealthStatus] = mapped_column(
        enum_column(HealthStatus, length=32),
        default=HealthStatus.UNKNOWN,
        server_default=HealthStatus.UNKNOWN.value,
        nullable=False,
    )
    #: Fraction 0..1 over the scoring window. Null until the window has enough
    #: delivered attempts to be meaningful.
    answer_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    scored_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    spam_complaints: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    carrier_block_events: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    health_evaluated_at: Mapped[Optional[datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )

    # --- STIR/SHAKEN, read from the carrier, never assumed -------------------
    attestation: Mapped[Attestation] = mapped_column(
        enum_column(Attestation, length=16),
        default=Attestation.UNKNOWN,
        server_default=Attestation.UNKNOWN.value,
        nullable=False,
    )
    attestation_source: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    attestation_checked_at: Mapped[Optional[datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )

    last_rotated_at: Mapped[Optional[datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )
    released_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    replaced_by_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("phone_numbers.id", ondelete="SET NULL"), nullable=True
    )

    tenant: Mapped[Tenant] = relationship()
    assigned_to: Mapped[Optional[User]] = relationship(foreign_keys=[assigned_to_user_id])


class CarrierTrunk(TimestampMixin, Base):
    """A SIP trunk at a carrier, and its registration with a voice engine.

    Its own table rather than columns on :class:`PhoneNumber` because the
    relationship is genuinely one-to-many: one trunk carries every number an
    organisation dials out on, and the voice engine holds one credential for
    it. Putting the secret on each number would store the same secret many
    times and create a trunk per DID where one is needed.

    ``secret`` is the only copy. Carriers accept a trunk password on create and
    never return it, so if this row is lost the trunk cannot be re-registered
    with a voice engine and has to be recreated at the carrier.
    """

    __tablename__ = "carrier_trunks"
    __table_args__ = (
        UniqueConstraint("provider", "trunk_id", name="uq_carrier_trunks_provider_trunk_id"),
        Index("ix_carrier_trunks_tenant_id_provider", "tenant_id", "provider"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: The carrier the trunk lives at.
    provider: Mapped[Provider] = mapped_column(
        enum_column(Provider, length=32), nullable=False
    )

    #: Carrier-side identifiers.
    trunk_id: Mapped[str] = mapped_column(String(128), nullable=False)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    #: SIP host the voice engine registers against.
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Encrypted; see ``app.core.security``. Never returned by the API.
    secret: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    caller_id_number: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )

    #: Which engine this trunk has been registered with, and the credential it
    #: was given there. Null until the bridge has been built, which is what
    #: makes a number on this trunk actually dialable.
    voice_engine: Mapped[Optional[Provider]] = mapped_column(
        enum_column(Provider, length=32), nullable=True
    )
    voice_engine_credential_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    tenant: Mapped[Tenant] = relationship()


class NumberReputationEvent(Base):
    """Evidence behind a number's health score.

    Every score the product displays must be reconstructable from these rows.
    """

    __tablename__ = "number_reputation_events"
    __table_args__ = (
        Index(
            "ix_number_reputation_events_phone_number_id_occurred_at",
            "phone_number_id",
            "occurred_at",
        ),
        Index(
            "ix_number_reputation_events_phone_number_id_event_type",
            "phone_number_id",
            "event_type",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    phone_number_id: Mapped[int] = mapped_column(
        ForeignKey("phone_numbers.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[ReputationEventType] = mapped_column(
        enum_column(ReputationEventType, length=32), nullable=False
    )
    #: Where the signal came from: a provider name, "carrier_api", or a user id.
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    call_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("calls.id", ondelete="SET NULL"), nullable=True
    )
    detail: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        UTCDateTime, server_default=func.now(), nullable=False
    )


class Queue(TimestampMixin, Base):
    __tablename__ = "queues"
    __table_args__ = (
        Index("ix_queues_tenant_id_name", "tenant_id", "name", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Carrier-side queue/conference name this maps to.
    provider_queue_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    strategy: Mapped[str] = mapped_column(
        String(32), default="round_robin", server_default="round_robin", nullable=False
    )
    overflow_target: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    max_wait_seconds: Mapped[int] = mapped_column(
        Integer, default=300, server_default="300", nullable=False
    )


class CallTransferLog(Base):
    __tablename__ = "call_transfer_logs"
    __table_args__ = (
        Index("ix_call_transfer_logs_tenant_id_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_call_sid: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    #: Null when the AI agent itself handed the call off. Every other transfer
    #: is a person's decision and records whose.
    from_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    to_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    to_queue_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("queues.id", ondelete="SET NULL"), nullable=True
    )
    to_phone_e164: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    #: A PBX extension or queue the call was handed to.
    to_sip_uri: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    transfer_type: Mapped[TransferType] = mapped_column(
        enum_column(TransferType, length=32), nullable=False
    )
    status: Mapped[TransferStatus] = mapped_column(
        enum_column(TransferStatus, length=32),
        default=TransferStatus.INITIATED,
        server_default=TransferStatus.INITIATED.value,
        nullable=False,
    )
    conference_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    failure_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, server_default=func.now(), nullable=False
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )


class SupervisorSession(Base):
    """A supervisor's monitoring session against a live call.

    ``status`` only reaches ``ACTIVE`` once the carrier has confirmed the
    supervisor leg joined; a failed attempt is recorded as ``FAILED`` so the
    trail never claims monitoring that did not occur.
    """

    __tablename__ = "supervisor_sessions"
    __table_args__ = (
        Index("ix_supervisor_sessions_tenant_id_status", "tenant_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    supervisor_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agent_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    provider_call_sid: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    conference_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    supervisor_call_sid: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    mode: Mapped[SupervisorMode] = mapped_column(
        enum_column(SupervisorMode, length=32), nullable=False
    )
    status: Mapped[SupervisorSessionStatus] = mapped_column(
        enum_column(SupervisorSessionStatus, length=32),
        default=SupervisorSessionStatus.REQUESTED,
        server_default=SupervisorSessionStatus.REQUESTED.value,
        nullable=False,
    )
    failure_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        UTCDateTime, server_default=func.now(), nullable=False
    )
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

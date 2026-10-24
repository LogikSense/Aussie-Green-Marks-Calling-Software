"""Campaigns, their leads, and the individual call attempts made against them."""
from __future__ import annotations

from datetime import datetime, time
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.enum_type import enum_column
from app.db.types import JSONType, UTCDateTime, Money
from app.models.crm import Customer
from app.models.enums import (
    CallDirection,
    CallKind,
    CallOutcome,
    CallStatus,
    CampaignStatus,
    LeadStatus,
    Provider,
)
from app.models.telephony import PhoneNumber
from app.models.tenancy import Tenant, User


class CallProcess(TimestampMixin, Base):
    """A reusable AI calling process the organisation defines itself.

    Purpose, script, opening line, voice, hand-offs and the answers the agent
    must capture, written once in the portal and used by campaigns, single
    calls and inbound numbers alike. On Vapi it is mirrored as an assistant
    the platform creates and keeps in step; the portal is the source of truth.
    """

    __tablename__ = "call_processes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_call_processes_tenant_id_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    #: What the process is for, in the organisation's words. Shown to people,
    #: and given to the agent as the goal it is working towards.
    purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    #: The agent's instructions. ``{{variable}}`` placeholders are filled from
    #: the contact at call time.
    script: Mapped[str] = mapped_column(Text, nullable=False)
    #: Spoken first, word for word, when the call connects.
    first_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    voice_settings: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    handoff_settings: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    #: The answers the agent must capture: ``[{key, label, type, options,
    #: description}]``. Each call stores what it captured under these keys.
    capture_fields: Mapped[list] = mapped_column(JSONType, default=list, nullable=False)

    # The Vapi mirror. Null until the process has been synced to Vapi.
    vapi_assistant_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    vapi_handoff_tool_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    vapi_structured_output_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    #: Vapi's own ``updatedAt`` after the last sync: a later one means someone
    #: changed the assistant inside Vapi.
    vapi_synced_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    vapi_sync_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class Campaign(TimestampMixin, Base):
    """An outbound calling programme.

    Pacing and calling-window fields are what make the dialer lawful and
    operable: they are enforced by the runner, not advisory.
    """

    __tablename__ = "campaigns"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_campaigns_tenant_id_name"),
        Index("ix_campaigns_tenant_id_status", "tenant_id", "status"),
        CheckConstraint(
            "max_concurrent_calls >= 1 AND max_concurrent_calls <= 200",
            name="max_concurrent_calls_range",
        ),
        CheckConstraint("max_attempts >= 1 AND max_attempts <= 10", name="max_attempts_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    status: Mapped[CampaignStatus] = mapped_column(
        enum_column(CampaignStatus, length=32),
        default=CampaignStatus.DRAFT,
        server_default=CampaignStatus.DRAFT.value,
        nullable=False,
    )

    # --- which agent answers ------------------------------------------------
    provider: Mapped[Provider] = mapped_column(
        enum_column(Provider, length=32), nullable=False
    )
    #: Provider-side agent identifier (Vapi assistantId). Null for SignalWire,
    #: whose agent is defined by ``agent_prompt``.
    voice_agent_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    #: Per-campaign instruction override; falls back to the tenant prompt.
    agent_prompt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    #: How the agent sounds: an ElevenLabs voice and its tuning. Null falls
    #: back to the organisation default, and then to whatever the engine is
    #: already set to. Held as one document rather than seven columns because
    #: it is configuration passed through to the engine verbatim — never
    #: filtered, sorted or joined on. The shape is defined and validated once,
    #: by ``app.schemas.models.VoiceSettings``.
    voice_settings: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    #: Where the agent may hand the call to a person — PBX extensions, queues,
    #: numbers. Same document discipline as ``voice_settings``; shape owned by
    #: ``app.schemas.models.HandoffSettings``. Null falls back to the
    #: organisation default; no default means the agent cannot hand off.
    handoff_settings: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    #: The engine-side identifier of the tool that renders ``handoff_settings``
    #: on an engine that hosts the agent (Vapi's transferCall tool id). Kept so
    #: a change updates the one tool rather than creating another each time.
    handoff_tool_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    #: The process the campaign's calls run. Null for a campaign configured
    #: field by field before processes existed.
    process_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("call_processes.id", ondelete="RESTRICT"), nullable=True, index=True
    )

    # --- pacing and retry policy -------------------------------------------
    max_concurrent_calls: Mapped[int] = mapped_column(
        Integer, default=5, server_default="5", nullable=False
    )
    calls_per_minute: Mapped[int] = mapped_column(
        Integer, default=20, server_default="20", nullable=False
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, default=3, server_default="3", nullable=False
    )
    retry_backoff_minutes: Mapped[int] = mapped_column(
        Integer, default=60, server_default="60", nullable=False
    )

    # --- calling window (recipient local time) ------------------------------
    calling_window_start: Mapped[time] = mapped_column(
        Time, default=time(9, 0), server_default="09:00:00", nullable=False
    )
    calling_window_end: Mapped[time] = mapped_column(
        Time, default=time(20, 0), server_default="20:00:00", nullable=False
    )
    #: ISO weekday numbers (1=Monday..7=Sunday) on which dialling is permitted.
    calling_days: Mapped[Optional[list]] = mapped_column(JSONType, nullable=True)
    #: Fallback zone when a contact has no timezone of its own.
    default_timezone: Mapped[str] = mapped_column(
        String(64), default="UTC", server_default="UTC", nullable=False
    )

    starts_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    ends_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

    tenant: Mapped[Tenant] = relationship()
    created_by: Mapped[Optional[User]] = relationship(foreign_keys=[created_by_user_id])


class CampaignLead(TimestampMixin, Base):
    """Membership of one contact in one campaign, plus its dialling state.

    The dialer claims rows here with ``SELECT ... FOR UPDATE SKIP LOCKED``; the
    ``(campaign_id, status, next_attempt_at)`` index is what keeps that claim
    O(batch) rather than O(table).
    """

    __tablename__ = "campaign_leads"
    __table_args__ = (
        UniqueConstraint("campaign_id", "customer_id", name="uq_campaign_leads_campaign_id_customer_id"),
        Index("ix_campaign_leads_campaign_id_status_next_attempt_at", "campaign_id", "status", "next_attempt_at"),
        Index("ix_campaign_leads_tenant_id_status", "tenant_id", "status"),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )

    status: Mapped[LeadStatus] = mapped_column(
        enum_column(LeadStatus, length=32),
        default=LeadStatus.PENDING,
        server_default=LeadStatus.PENDING.value,
        nullable=False,
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        UTCDateTime, nullable=True
    )
    last_outcome: Mapped[Optional[CallOutcome]] = mapped_column(
        enum_column(CallOutcome, length=32), nullable=True
    )
    #: Why a lead stopped being dialable, in words an operator can act on.
    status_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    #: Set while a worker holds the row, so a crashed worker's claim can be
    #: reclaimed after a lease timeout instead of stranding the lead.
    claimed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    claimed_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    customer: Mapped[Customer] = relationship()
    campaign: Mapped[Campaign] = relationship()


class Call(TimestampMixin, Base):
    """One dial attempt.

    A lead may be attempted several times; each attempt is a row here. This is
    what makes answer-rate per caller ID, cost reconciliation and retry history
    computable instead of estimated.
    """

    __tablename__ = "calls"
    __table_args__ = (
        UniqueConstraint("provider", "provider_call_id", name="uq_calls_provider_provider_call_id"),
        Index("ix_calls_tenant_id_created_at", "tenant_id", "created_at"),
        Index("ix_calls_tenant_id_status", "tenant_id", "status"),
        Index("ix_calls_tenant_id_kind", "tenant_id", "kind"),
        Index("ix_calls_from_number_id_ended_at", "from_number_id", "ended_at"),
        Index("ix_calls_campaign_id_outcome", "campaign_id", "outcome"),
        CheckConstraint("duration_seconds IS NULL OR duration_seconds >= 0", name="duration_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )

    provider: Mapped[Provider] = mapped_column(
        enum_column(Provider, length=32), nullable=False
    )
    #: Provider-assigned call identifier. Null only in the brief window between
    #: creating the row and the provider accepting the dial request.
    provider_call_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)

    direction: Mapped[CallDirection] = mapped_column(
        enum_column(CallDirection, length=16),
        default=CallDirection.OUTBOUND,
        server_default=CallDirection.OUTBOUND.value,
        nullable=False,
    )
    #: Whether the AI or a person spoke for the organisation. Reporting keeps
    #: the two apart: a human call says nothing about the agent's prompt, and
    #: an AI call nothing about a person's performance.
    kind: Mapped[CallKind] = mapped_column(
        enum_column(CallKind, length=16),
        default=CallKind.AI,
        server_default=CallKind.AI.value,
        nullable=False,
    )

    campaign_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("campaigns.id", ondelete="SET NULL"), nullable=True, index=True
    )
    lead_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("campaign_leads.id", ondelete="SET NULL"), nullable=True, index=True
    )
    customer_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    initiated_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    from_number_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("phone_numbers.id", ondelete="SET NULL"), nullable=True
    )
    from_number: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    to_number: Mapped[str] = mapped_column(String(20), nullable=False)

    status: Mapped[CallStatus] = mapped_column(
        enum_column(CallStatus, length=32),
        default=CallStatus.QUEUED,
        server_default=CallStatus.QUEUED.value,
        nullable=False,
    )
    outcome: Mapped[Optional[CallOutcome]] = mapped_column(
        enum_column(CallOutcome, length=32), nullable=True
    )
    #: Raw provider reason code, kept for support and for extending the mapper.
    provider_ended_reason: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    queued_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    answered_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    duration_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    recording_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    transcript: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    #: Sentiment as reported by the voice provider's own analysis, when it
    #: supplies one. Never inferred locally.
    sentiment_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sentiment_label: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    #: The process the call ran, and what the agent captured for its fields.
    process_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("call_processes.id", ondelete="SET NULL"), nullable=True, index=True
    )
    answers: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)

    #: Credits charged for this call, settled once duration is known.
    cost_credits: Mapped[Optional[Decimal]] = mapped_column(Money, nullable=True)
    billed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

    #: Last full provider snapshot, retained for support and re-derivation.
    provider_payload: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)

    campaign: Mapped[Optional[Campaign]] = relationship()
    lead: Mapped[Optional[CampaignLead]] = relationship()
    customer: Mapped[Optional[Customer]] = relationship()
    from_phone_number: Mapped[Optional[PhoneNumber]] = relationship()

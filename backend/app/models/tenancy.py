"""Tenant, user, tenant-level integration settings, and the audit trail."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.enum_type import enum_column
from app.db.types import JSONType, Money, UTCDateTime
from app.models.enums import (
    AutomationAction,
    AutomationRunOutcome,
    Role,
    UserDevice,
    TenantStatus,
    WebhookDeliveryStatus,
    WebhookEvent,
)


def role_column(default: Role = Role.AGENT) -> Mapped[Role]:
    return mapped_column(
        enum_column(Role, length=32),
        default=default,
        server_default=default.value,
        nullable=False,
    )


class Tenant(TimestampMixin, Base):
    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    status: Mapped[TenantStatus] = mapped_column(
        enum_column(TenantStatus, length=32),
        default=TenantStatus.ACTIVE,
        server_default=TenantStatus.ACTIVE.value,
        nullable=False,
    )
    white_label_config: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)

    users: Mapped[list["User"]] = relationship(back_populates="tenant")


class User(TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_tenant_id_role", "tenant_id", "role"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    role: Mapped[Role] = role_column()
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

    # How this person is reached for a human call: the browser softphone,
    # their own phone, or a desk phone / PBX extension. The customer never
    # sees the phone number or the SIP address; both are the platform's
    # business only, which is why they live here and not on a public profile.
    device: Mapped[UserDevice] = mapped_column(
        enum_column(UserDevice, length=16),
        default=UserDevice.BROWSER,
        server_default=UserDevice.BROWSER.value,
        nullable=False,
    )
    phone_e164: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    sip_uri: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    tenant: Mapped[Tenant] = relationship(back_populates="users")

    @property
    def display_name(self) -> str:
        return (self.full_name or "").strip() or self.email


class TenantSettings(TimestampMixin, Base):
    """Integration configuration for an organisation.

    Credentials are stored encrypted (see ``app.core.security``); the service
    layer is the only place that decrypts them, and the API never returns them
    in clear text.
    """

    __tablename__ = "tenant_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )

    # Voice AI
    voice_ai_provider: Mapped[str] = mapped_column(String(32), default="", server_default="", nullable=False)
    ai_agent_prompt: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    vapi_api_key: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    vapi_assistant_id: Mapped[str] = mapped_column(String(255), default="", server_default="", nullable=False)
    vapi_phone_number_id: Mapped[str] = mapped_column(String(255), default="", server_default="", nullable=False)

    # Voice (ElevenLabs). The key is needed only to browse and use the
    # organisation's *own* voices; stock voices resolve without one. Speech is
    # rendered and billed by the voice engine, not by this platform.
    elevenlabs_api_key: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    #: Organisation-wide default, used by any campaign that does not choose its
    #: own. Same shape as ``Campaign.voice_settings`` so one resolver serves
    #: both; see ``app.schemas.models.VoiceSettings`` for the shape.
    voice_settings: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    #: Organisation-wide hand-off destinations, used by any campaign without
    #: its own. Same shape as ``Campaign.handoff_settings``.
    handoff_settings: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    handoff_tool_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    # Carrier (Crazytel). Tenant-owned: the organisation's own account, so
    # carrier billing and the carrier's per-account request quota are theirs.
    crazytel_api_key: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    #: Carrier-side references for the registered service address and account
    #: holder that an Australian number must be bought against. References
    #: rather than the personal data itself: that stays at the carrier, which
    #: is where the regulator expects it to be held.
    crazytel_address_id: Mapped[str] = mapped_column(String(64), default="", server_default="", nullable=False)
    crazytel_person_id: Mapped[str] = mapped_column(String(64), default="", server_default="", nullable=False)

    # Contact source
    crm_endpoint: Mapped[str] = mapped_column(String(512), default="", server_default="", nullable=False)
    crm_api_key: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)

    # Outbound notifications
    webhook_url: Mapped[str] = mapped_column(String(512), default="", server_default="", nullable=False)
    webhook_secret: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    #: What Vapi presents when it calls this platform back about a call on a
    #: number this platform connected. Generated here and handed to Vapi with
    #: the callback address; never typed by anyone. Separate from
    #: ``webhook_secret``, which is given to the organisation's own systems.
    vapi_server_secret: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)

    # Omnichannel
    chatwoot_url: Mapped[str] = mapped_column(String(512), default="", server_default="", nullable=False)
    chatwoot_account_id: Mapped[str] = mapped_column(String(100), default="", server_default="", nullable=False)
    chatwoot_access_token: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    chatwoot_webhook_secret: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)

    # Outbound webhooks. Which events this organisation wants; null means all.
    webhook_events: Mapped[Optional[list]] = mapped_column(JSONType, nullable=True)
    #: Balance at or below which ``wallet.low`` is raised. Zero means never.
    low_balance_threshold: Mapped[Decimal] = mapped_column(
        Money, default=Decimal("0"), server_default="0", nullable=False
    )
    #: The process used wherever none is chosen: a single AI call, an inbound
    #: number without its own, a campaign without its own.
    default_process_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("call_processes.id", ondelete="RESTRICT", use_alter=True), nullable=True
    )

    # Caller-ID reputation policy
    auto_rotation_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    min_health_threshold: Mapped[int] = mapped_column(
        Integer, default=40, server_default="40", nullable=False
    )

    tenant: Mapped[Tenant] = relationship()


class WebhookDelivery(Base):
    """One attempt-series to tell an organisation's endpoint about one event.

    Durable on purpose: an event is written here inside the transaction that
    produced it, so a tenant endpoint that is down, slow or misconfigured loses
    nothing — the worker keeps trying on a backoff, and the operator can see
    every attempt and redeliver by hand. ``url`` is the endpoint as it was when
    the event happened; changing the setting later does not rewrite history.
    """

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        Index("ix_webhook_deliveries_status_next_attempt_at", "status", "next_attempt_at"),
        Index("ix_webhook_deliveries_tenant_id_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Stable identifier the receiver can deduplicate on; retries reuse it.
    event_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    event: Mapped[WebhookEvent] = mapped_column(enum_column(WebhookEvent, length=48), nullable=False)
    url: Mapped[str] = mapped_column(String(512), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONType, nullable=False)

    status: Mapped[WebhookDeliveryStatus] = mapped_column(
        enum_column(WebhookDeliveryStatus, length=16),
        default=WebhookDeliveryStatus.PENDING,
        server_default=WebhookDeliveryStatus.PENDING.value,
        nullable=False,
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    last_status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    #: Why the last attempt did not count as delivered, in words.
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, server_default=func.now(), nullable=False
    )


class AutomationRule(TimestampMixin, Base):
    """When *event* happens, if *conditions* hold, do *action*.

    Deliberately not a workflow engine: one event, a flat list of conditions
    that must all hold, one action from a short list of things the product
    already does. That covers "voicemail twice → move to the follow-up
    campaign" without a designer nobody asked for, and every rule can be read
    in one sentence.
    """

    __tablename__ = "automation_rules"
    __table_args__ = (
        Index("ix_automation_rules_tenant_id_event_enabled", "tenant_id", "event", "enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    event: Mapped[WebhookEvent] = mapped_column(enum_column(WebhookEvent, length=48), nullable=False)
    #: ``[{"field": "outcome", "op": "eq", "value": "voicemail"}, ...]`` — all
    #: must hold. Shape owned by ``app.schemas.models.RuleCondition``.
    conditions: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    action: Mapped[AutomationAction] = mapped_column(enum_column(AutomationAction, length=32), nullable=False)
    #: What the action needs: a campaign id, a status, a reason.
    action_params: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    last_run_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    run_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class AutomationRun(Base):
    """One evaluation of one rule against one event, and what came of it.

    Kept so an operator can answer "why didn't my rule fire?" from the screen
    rather than from the logs: every event the rule was offered is here, with
    whether the conditions held and what the action did.
    """

    __tablename__ = "automation_runs"
    __table_args__ = (
        Index("ix_automation_runs_tenant_id_created_at", "tenant_id", "created_at"),
        Index("ix_automation_runs_rule_id_created_at", "rule_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule_id: Mapped[int] = mapped_column(
        ForeignKey("automation_rules.id", ondelete="CASCADE"), nullable=False
    )
    event: Mapped[WebhookEvent] = mapped_column(enum_column(WebhookEvent, length=48), nullable=False)
    #: The event's stable id, shared with its webhook delivery when one exists.
    event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    outcome: Mapped[AutomationRunOutcome] = mapped_column(
        enum_column(AutomationRunOutcome, length=16), nullable=False
    )
    #: What happened, in words: which condition failed, what the action did,
    #: or why it could not.
    detail: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, server_default=func.now(), nullable=False)


class AuditLog(Base):
    """Append-only record of privileged actions.

    Written only after the action it describes has actually succeeded, so the
    trail cannot assert something that did not happen.
    """

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_tenant_id_created_at", "tenant_id", "created_at"),
        Index("ix_audit_logs_tenant_id_action", "tenant_id", "action"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    actor_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    entity_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    detail: Mapped[Optional[dict]] = mapped_column(JSONType, nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, server_default=func.now(), nullable=False
    )

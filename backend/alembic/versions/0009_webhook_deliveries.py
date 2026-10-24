"""Outbound webhooks: a durable delivery log, and what each organisation wants.

``webhook_url`` and ``webhook_secret`` existed and nothing ever used them. This
adds the table every event is written to inside the transaction that produced
it, the per-organisation event selection (null = everything), and the balance
threshold that raises ``wallet.low``.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

JSON_COLUMN = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")

revision = "0009_webhook_deliveries"
down_revision = "0008_customer_notes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_settings", sa.Column("webhook_events", JSON_COLUMN, nullable=True))
    op.add_column(
        "tenant_settings",
        sa.Column("low_balance_threshold", sa.Numeric(14, 4), server_default="0", nullable=False),
    )
    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column(
            "event",
            sa.Enum(
                "CALL_COMPLETED", "CALL_HANDED_OFF", "CAMPAIGN_STARTED", "CAMPAIGN_PAUSED",
                "CAMPAIGN_COMPLETED", "CONTACT_CREATED", "CONTACTS_IMPORTED", "NUMBER_ROTATED",
                "WALLET_LOW", "WEBHOOK_TEST",
                name="webhookevent", native_enum=False, length=48,
            ),
            nullable=False,
        ),
        sa.Column("url", sa.String(length=512), nullable=False),
        sa.Column("payload", JSON_COLUMN, nullable=False),
        sa.Column(
            "status",
            sa.Enum("PENDING", "DELIVERED", "FAILED", name="webhookdeliverystatus", native_enum=False, length=16),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status_code", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id", name="uq_webhook_deliveries_event_id"),
    )
    op.create_index("ix_webhook_deliveries_tenant_id", "webhook_deliveries", ["tenant_id"])
    op.create_index(
        "ix_webhook_deliveries_status_next_attempt_at", "webhook_deliveries", ["status", "next_attempt_at"]
    )
    op.create_index(
        "ix_webhook_deliveries_tenant_id_created_at", "webhook_deliveries", ["tenant_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_deliveries_tenant_id_created_at", table_name="webhook_deliveries")
    op.drop_index("ix_webhook_deliveries_status_next_attempt_at", table_name="webhook_deliveries")
    op.drop_index("ix_webhook_deliveries_tenant_id", table_name="webhook_deliveries")
    op.drop_table("webhook_deliveries")
    op.drop_column("tenant_settings", "low_balance_threshold")
    op.drop_column("tenant_settings", "webhook_events")

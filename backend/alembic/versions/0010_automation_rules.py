"""Rules: when an event happens, if conditions hold, do one thing.

Additive. Rules and their run log cascade with the organisation.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

JSON_COLUMN = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")
EVENT = sa.Enum(
    "CALL_COMPLETED", "CALL_HANDED_OFF", "CAMPAIGN_STARTED", "CAMPAIGN_PAUSED", "CAMPAIGN_COMPLETED",
    "CONTACT_CREATED", "CONTACTS_IMPORTED", "NUMBER_ROTATED", "WALLET_LOW", "WEBHOOK_TEST",
    name="webhookevent", native_enum=False, length=48,
)

revision = "0010_automation_rules"
down_revision = "0009_webhook_deliveries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "automation_rules",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("event", EVENT, nullable=False),
        sa.Column("conditions", JSON_COLUMN, nullable=False),
        sa.Column(
            "action",
            sa.Enum("ADD_TO_CAMPAIGN", "SET_CONTACT_STATUS", "ADD_TO_DO_NOT_CALL", "SEND_WEBHOOK",
                    name="automationaction", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("action_params", JSON_COLUMN, nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("run_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_automation_rules_tenant_id", "automation_rules", ["tenant_id"])
    op.create_index("ix_automation_rules_created_at", "automation_rules", ["created_at"])
    op.create_index(
        "ix_automation_rules_tenant_id_event_enabled", "automation_rules", ["tenant_id", "event", "enabled"]
    )

    op.create_table(
        "automation_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("rule_id", sa.Integer(), nullable=False),
        sa.Column("event", EVENT, nullable=False),
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column(
            "outcome",
            sa.Enum("SKIPPED", "APPLIED", "FAILED", name="automationrunoutcome", native_enum=False, length=16),
            nullable=False,
        ),
        sa.Column("detail", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["rule_id"], ["automation_rules.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_automation_runs_tenant_id", "automation_runs", ["tenant_id"])
    op.create_index("ix_automation_runs_tenant_id_created_at", "automation_runs", ["tenant_id", "created_at"])
    op.create_index("ix_automation_runs_rule_id_created_at", "automation_runs", ["rule_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_automation_runs_rule_id_created_at", table_name="automation_runs")
    op.drop_index("ix_automation_runs_tenant_id_created_at", table_name="automation_runs")
    op.drop_index("ix_automation_runs_tenant_id", table_name="automation_runs")
    op.drop_table("automation_runs")
    op.drop_index("ix_automation_rules_tenant_id_event_enabled", table_name="automation_rules")
    op.drop_index("ix_automation_rules_created_at", table_name="automation_rules")
    op.drop_index("ix_automation_rules_tenant_id", table_name="automation_rules")
    op.drop_table("automation_rules")

"""Call processes: reusable AI calling processes the organisation defines.

Additive. Every new reference is nullable, so existing campaigns, numbers and
calls keep working exactly as before until a process is chosen for them.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

JSON_COLUMN = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")

revision = "0013_call_processes"
down_revision = "0012_human_calling"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "call_processes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=True),
        sa.Column("script", sa.Text(), nullable=False),
        sa.Column("first_message", sa.Text(), nullable=True),
        sa.Column("voice_settings", JSON_COLUMN, nullable=True),
        sa.Column("handoff_settings", JSON_COLUMN, nullable=True),
        sa.Column("capture_fields", JSON_COLUMN, nullable=False),
        sa.Column("vapi_assistant_id", sa.String(length=128), nullable=True),
        sa.Column("vapi_handoff_tool_id", sa.String(length=128), nullable=True),
        sa.Column("vapi_structured_output_id", sa.String(length=128), nullable=True),
        sa.Column("vapi_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("vapi_sync_error", sa.Text(), nullable=True),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_call_processes_tenant_id_name"),
    )
    op.create_index("ix_call_processes_tenant_id", "call_processes", ["tenant_id"])
    op.create_index("ix_call_processes_created_at", "call_processes", ["created_at"])

    with op.batch_alter_table("campaigns") as batch:
        batch.add_column(sa.Column("process_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_campaigns_process_id_call_processes", "call_processes", ["process_id"], ["id"], ondelete="RESTRICT"
        )
        batch.create_index("ix_campaigns_process_id", ["process_id"])
    with op.batch_alter_table("phone_numbers") as batch:
        batch.add_column(sa.Column("process_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_phone_numbers_process_id_call_processes", "call_processes", ["process_id"], ["id"], ondelete="RESTRICT"
        )
    with op.batch_alter_table("tenant_settings") as batch:
        batch.add_column(sa.Column("default_process_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_tenant_settings_default_process_id_call_processes", "call_processes",
            ["default_process_id"], ["id"], ondelete="RESTRICT",
        )
    with op.batch_alter_table("calls") as batch:
        batch.add_column(sa.Column("process_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("answers", JSON_COLUMN, nullable=True))
        batch.create_foreign_key(
            "fk_calls_process_id_call_processes", "call_processes", ["process_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_index("ix_calls_process_id", ["process_id"])


def downgrade() -> None:
    with op.batch_alter_table("calls") as batch:
        batch.drop_index("ix_calls_process_id")
        batch.drop_constraint("fk_calls_process_id_call_processes", type_="foreignkey")
        batch.drop_column("answers")
        batch.drop_column("process_id")
    with op.batch_alter_table("tenant_settings") as batch:
        batch.drop_constraint("fk_tenant_settings_default_process_id_call_processes", type_="foreignkey")
        batch.drop_column("default_process_id")
    with op.batch_alter_table("phone_numbers") as batch:
        batch.drop_constraint("fk_phone_numbers_process_id_call_processes", type_="foreignkey")
        batch.drop_column("process_id")
    with op.batch_alter_table("campaigns") as batch:
        batch.drop_index("ix_campaigns_process_id")
        batch.drop_constraint("fk_campaigns_process_id_call_processes", type_="foreignkey")
        batch.drop_column("process_id")
    op.drop_index("ix_call_processes_created_at", table_name="call_processes")
    op.drop_index("ix_call_processes_tenant_id", table_name="call_processes")
    op.drop_table("call_processes")

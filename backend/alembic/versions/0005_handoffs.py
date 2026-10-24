"""Hand-offs: where an agent may pass a call to a person, and who did.

Additive. ``handoff_settings`` mirrors ``voice_settings`` — one validated
document per campaign and per organisation — and ``handoff_tool_id`` remembers
the engine-side tool that renders it, so a change updates that tool instead of
creating another.

``call_transfer_logs.from_user_id`` becomes nullable: when the AI agent itself
hands a call off there is no person to record, and inventing one would be a
lie in the audit trail. ``to_sip_uri`` joins ``to_phone_e164`` and
``to_user_id`` as the third kind of place a call can go — an extension or a
queue on the organisation's own PBX.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

JSON_COLUMN = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")

revision = "0005_handoffs"
down_revision = "0004_carrier_trunks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("campaigns", sa.Column("handoff_settings", JSON_COLUMN, nullable=True))
    op.add_column("campaigns", sa.Column("handoff_tool_id", sa.String(length=128), nullable=True))
    op.add_column("tenant_settings", sa.Column("handoff_settings", JSON_COLUMN, nullable=True))
    op.add_column(
        "tenant_settings", sa.Column("handoff_tool_id", sa.String(length=128), nullable=True)
    )

    with op.batch_alter_table("call_transfer_logs") as batch:
        batch.alter_column("from_user_id", existing_type=sa.Integer(), nullable=True)
        batch.add_column(sa.Column("to_sip_uri", sa.String(length=255), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("call_transfer_logs") as batch:
        batch.drop_column("to_sip_uri")
        # Rows the agent created have no user; they cannot survive the
        # constraint coming back, and deleting an audit row silently is worse
        # than refusing.
        batch.alter_column("from_user_id", existing_type=sa.Integer(), nullable=False)

    op.drop_column("tenant_settings", "handoff_tool_id")
    op.drop_column("tenant_settings", "handoff_settings")
    op.drop_column("campaigns", "handoff_tool_id")
    op.drop_column("campaigns", "handoff_settings")

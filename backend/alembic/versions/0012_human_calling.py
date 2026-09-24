"""Human calling: a person's device, and which kind of call a row is.

Additive. ``calls.kind`` defaults to ``ai`` so every existing row keeps its
meaning; ``users.device`` defaults to the browser softphone, which is what
every existing user had.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_human_calling"
down_revision = "0011_vapi_server_secret"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("device", sa.String(length=16), server_default="browser", nullable=False),
    )
    op.add_column("users", sa.Column("phone_e164", sa.String(length=20), nullable=True))
    op.add_column("users", sa.Column("sip_uri", sa.String(length=255), nullable=True))
    op.add_column(
        "calls",
        sa.Column("kind", sa.String(length=16), server_default="ai", nullable=False),
    )
    op.create_index("ix_calls_tenant_id_kind", "calls", ["tenant_id", "kind"])


def downgrade() -> None:
    op.drop_index("ix_calls_tenant_id_kind", table_name="calls")
    op.drop_column("calls", "kind")
    op.drop_column("users", "sip_uri")
    op.drop_column("users", "phone_e164")
    op.drop_column("users", "device")

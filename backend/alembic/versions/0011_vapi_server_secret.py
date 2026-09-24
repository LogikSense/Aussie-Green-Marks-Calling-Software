"""The secret Vapi presents when calling this platform back.

Additive: one encrypted column on tenant settings, empty until a number is
connected while the deployment has a public address.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_vapi_server_secret"
down_revision = "0010_automation_rules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_settings",
        sa.Column("vapi_server_secret", sa.Text(), server_default="", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("tenant_settings", "vapi_server_secret")

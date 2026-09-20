"""Inbound policy: what answers when someone rings one of our numbers.

Additive. The default is the AI agent — that is what this product's numbers
are for — except where a number was already assigned to a person, which kept
that person's device ringing under the old implicit rule and keeps it now.
Inbound calls were previously answered but never recorded; this column is the
first half of fixing that, and the record itself is made by the webhook.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_inbound_policy"
down_revision = "0006_number_assignment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "phone_numbers",
        sa.Column(
            "inbound_policy",
            sa.Enum("AI", "PERSON", "NONE", name="numberinboundpolicy", native_enum=False, length=16),
            server_default="ai",
            nullable=False,
        ),
    )
    op.execute(
        sa.text(
            "UPDATE phone_numbers SET inbound_policy = 'person' "
            "WHERE assigned_to_user_id IS NOT NULL"
        )
    )


def downgrade() -> None:
    op.drop_column("phone_numbers", "inbound_policy")

"""Number assignment: a person, the AI pool, or nobody.

``assignment_type`` was a free string that only ever held ``"primary"``. It
now holds the ``NumberAssignment`` enum — ``agent`` for a person's device,
``ai`` for the campaign dialling pool — and the dialer excludes a person's
number from that pool. This migration renames the one existing value; no
column changes. Rows that were unassigned stay unassigned and stay dialable.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_number_assignment"
down_revision = "0005_handoffs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text("UPDATE phone_numbers SET assignment_type = 'agent' WHERE assignment_type = 'primary'")
    )


def downgrade() -> None:
    op.execute(
        sa.text("UPDATE phone_numbers SET assignment_type = 'primary' WHERE assignment_type = 'agent'")
    )
    # 'ai' has no pre-migration equivalent; those numbers become unassigned,
    # which in the old model still put them in the dialling pool.
    op.execute(sa.text("UPDATE phone_numbers SET assignment_type = NULL WHERE assignment_type = 'ai'"))

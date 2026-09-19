"""Customer notes: what a person wrote about a contact.

Additive. Notes are attributed to their author and cascade with the contact.
They are data about the customer, never instruction to the agent — nothing
here is read by any prompt.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_customer_notes"
down_revision = "0007_inbound_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "customer_notes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("author_user_id", sa.Integer(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["author_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_customer_notes_tenant_id", "customer_notes", ["tenant_id"])
    op.create_index("ix_customer_notes_created_at", "customer_notes", ["created_at"])
    op.create_index(
        "ix_customer_notes_customer_id_created_at", "customer_notes", ["customer_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_customer_notes_customer_id_created_at", table_name="customer_notes")
    op.drop_index("ix_customer_notes_created_at", table_name="customer_notes")
    op.drop_index("ix_customer_notes_tenant_id", table_name="customer_notes")
    op.drop_table("customer_notes")

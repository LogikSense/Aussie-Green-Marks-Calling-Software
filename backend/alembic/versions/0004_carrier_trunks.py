"""Crazytel: carrier registration, SIP trunks, and the bridge to a voice engine.

Additive only. Every column is nullable or defaulted, so existing numbers and
campaigns are untouched — a deployment that never adds a Crazytel key behaves
exactly as before.

``carrier_trunks`` is its own table rather than columns on ``phone_numbers``
because one trunk carries every number an organisation dials out on. Holding it
per number would store the same secret many times and imply a trunk per DID.

Note there is no change to the ``provider`` columns. They are ``VARCHAR(32)``
with no CHECK constraint — SQLAlchemy's ``native_enum=False`` emits one only
when asked — so a new member of the Provider enum needs no schema change. The
value is still validated in Python on the way in.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_carrier_trunks"
down_revision = "0003_voice_settings"
branch_labels = None
depends_on = None

PROVIDER = sa.Enum(
    "VAPI",
    "SIGNALWIRE",
    "TWILIO",
    "TELNYX",
    "CRAZYTEL",
    name="provider",
    native_enum=False,
    length=32,
)


def upgrade() -> None:
    op.create_table(
        "carrier_trunks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("provider", PROVIDER, nullable=False),
        sa.Column("trunk_id", sa.String(length=128), nullable=False),
        sa.Column("username", sa.String(length=128), nullable=False),
        sa.Column("host", sa.String(length=255), nullable=False),
        # Encrypted at rest. The carrier shows a trunk password once, so this
        # column is the only copy; losing it means recreating the trunk.
        sa.Column("secret", sa.Text(), server_default="", nullable=False),
        sa.Column("caller_id_number", sa.String(length=20), nullable=True),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("voice_engine", PROVIDER, nullable=True),
        sa.Column("voice_engine_credential_id", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "trunk_id", name="uq_carrier_trunks_provider_trunk_id"),
    )
    op.create_index("ix_carrier_trunks_tenant_id", "carrier_trunks", ["tenant_id"])
    # TimestampMixin indexes created_at on every table it is mixed into.
    op.create_index("ix_carrier_trunks_created_at", "carrier_trunks", ["created_at"])
    op.create_index(
        "ix_carrier_trunks_tenant_id_provider", "carrier_trunks", ["tenant_id", "provider"]
    )

    op.add_column("phone_numbers", sa.Column("trunk_id", sa.Integer(), nullable=True))
    op.create_index("ix_phone_numbers_trunk_id", "phone_numbers", ["trunk_id"])
    op.create_foreign_key(
        "fk_phone_numbers_trunk_id_carrier_trunks",
        "phone_numbers",
        "carrier_trunks",
        ["trunk_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "phone_numbers",
        sa.Column("voice_engine_number_id", sa.String(length=128), nullable=True),
    )

    op.add_column(
        "tenant_settings",
        sa.Column("crazytel_api_key", sa.Text(), server_default="", nullable=False),
    )
    op.add_column(
        "tenant_settings",
        sa.Column(
            "crazytel_address_id", sa.String(length=64), server_default="", nullable=False
        ),
    )
    op.add_column(
        "tenant_settings",
        sa.Column(
            "crazytel_person_id", sa.String(length=64), server_default="", nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_settings", "crazytel_person_id")
    op.drop_column("tenant_settings", "crazytel_address_id")
    op.drop_column("tenant_settings", "crazytel_api_key")

    op.drop_constraint(
        "fk_phone_numbers_trunk_id_carrier_trunks", "phone_numbers", type_="foreignkey"
    )
    op.drop_index("ix_phone_numbers_trunk_id", table_name="phone_numbers")
    op.drop_column("phone_numbers", "voice_engine_number_id")
    op.drop_column("phone_numbers", "trunk_id")

    op.drop_index("ix_carrier_trunks_tenant_id_provider", table_name="carrier_trunks")
    op.drop_index("ix_carrier_trunks_created_at", table_name="carrier_trunks")
    op.drop_index("ix_carrier_trunks_tenant_id", table_name="carrier_trunks")
    op.drop_table("carrier_trunks")

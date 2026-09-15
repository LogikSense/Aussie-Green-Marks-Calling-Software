"""Voice selection: an ElevenLabs voice per campaign and per organisation.

Additive only. Every column is nullable or defaulted, so an existing campaign
keeps dialling with whatever voice its engine is already configured to use —
``NULL`` here means "unchanged", not "silent".

The two ``voice_settings`` columns hold the same document shape, defined and
validated once by ``app.schemas.models.VoiceSettings``. JSON rather than seven
columns twice over because the value is configuration handed to the engine
verbatim: it is never filtered, sorted or joined on.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

#: Spelled out rather than imported from ``app.db.types``: a migration records
#: what was applied at a point in time, so it must not shift when the
#: application's type aliases do.
JSON_COLUMN = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")

revision = "0003_voice_settings"
down_revision = "0002_drop_legacy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("campaigns", sa.Column("voice_settings", JSON_COLUMN, nullable=True))
    op.add_column(
        "tenant_settings", sa.Column("voice_settings", JSON_COLUMN, nullable=True)
    )
    op.add_column(
        "tenant_settings",
        sa.Column(
            "elevenlabs_api_key",
            sa.Text(),
            nullable=False,
            server_default="",
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_settings", "elevenlabs_api_key")
    op.drop_column("tenant_settings", "voice_settings")
    op.drop_column("campaigns", "voice_settings")

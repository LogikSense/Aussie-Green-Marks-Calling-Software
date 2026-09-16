"""Contract: drop the pre-Alembic tables.

The second half of the expand/contract pair begun in ``0001_baseline``. That
migration renamed the old tables to ``legacy_*`` and copied their rows into the
new schema, deliberately keeping the originals so the change could be undone
and the data inspected.

Run this once the new schema has been verified in the target environment. Until
it runs, ``alembic check`` reports drift — the legacy tables exist but are not
in the models — so this also restores that command's usefulness as a CI gate.

Downgrade does **not** recreate them. Their content was copied forward, not
moved, so the data still exists in the current tables; recreating empty shells
would imply a recovery this migration cannot provide. To go back, restore from
the backup taken before ``0001_baseline``.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_drop_legacy"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None

#: Renamed by 0001_baseline. Dropped children-first so foreign keys between
#: them do not block the drop.
LEGACY_TABLES = (
    "legacy_password_reset_tokens",
    "legacy_refresh_tokens",
    "legacy_api_keys",
    "legacy_campaign_leads",
    "legacy_call_transfer_logs",
    "legacy_supervisor_sessions",
    "legacy_transactions",
    "legacy_wallets",
    "legacy_user_settings",
    "legacy_queues",
    "legacy_twilio_phone_numbers",
    "legacy_campaigns",
    "legacy_customers",
    "legacy_audit_logs",
    "legacy_users",
    "legacy_tenants",
)

#: Never had a model or a route at any point in this repository's history.
#: Carried forward by neither migration, so there is nothing to preserve.
ORPHANED_TABLES = ("schedule_history",)


def _existing(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    present = _existing(bind)

    for table in LEGACY_TABLES + ORPHANED_TABLES:
        if table in present:
            # CASCADE so a foreign key from another legacy table cannot block
            # the drop; every dependent here is itself on the list.
            op.execute(sa.text(f'DROP TABLE IF EXISTS "{table}" CASCADE'))


def downgrade() -> None:
    """Intentionally not reversible.

    Recreating empty tables would satisfy the migration graph while restoring
    nothing, which is worse than refusing: it would let a rollback appear to
    succeed. The rows these tables held were copied into the current schema by
    0001_baseline and are still there.
    """
    raise NotImplementedError(
        "0002_drop_legacy cannot be undone. The legacy tables' contents were "
        "copied into the current schema by 0001_baseline and remain there. To "
        "return to the pre-migration schema, restore the backup taken before "
        "0001_baseline was applied."
    )

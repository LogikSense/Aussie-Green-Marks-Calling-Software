"""Baseline: tenant-scoped, provider-neutral schema.

Replaces the schema that was maintained by two divergent ad-hoc ALTER scripts.
It is written expand/contract: the existing tables are renamed to ``legacy_*``
and kept, the new schema is created alongside, and data is copied across with
the transformations below. A later migration drops the legacy tables once the
new schema has been verified in the target environment, so this step is
reversible and nothing is destroyed in place.

Deliberate data decisions, each recorded because the values being replaced were
asserted rather than measured:

* ``twilio_phone_numbers.answer_rate`` defaulted to 85.0 and was never written
  by any code path. It is migrated to NULL, not 85: the platform has no
  evidence of the real answer rate until calls are scored.
* ``stir_shaken_status`` defaulted to the literal ``"A (Full)"`` and was never
  read from a carrier. It is migrated to ``unknown`` pending a real lookup.
* ``health_score``/``health_status`` are derived values. They are cleared so the
  reputation service recomputes them from recorded evidence.
* Campaign leads whose ``vapi_call_id`` was locally fabricated (the ``vapi_``
  prefix minted by the old public scheduling endpoint) are not migrated into
  ``calls``: no such call exists at any provider.
* Campaigns are migrated as ``paused``, never ``running``, so enabling the new
  dialer cannot start calling real contacts without an explicit operator action.
* The lowest-numbered user in each tenant is promoted to ``admin``. Roles were
  never enforced before, so every existing account had effective admin access;
  this preserves exactly one administrator per tenant rather than locking the
  organisation out of its own settings.
* ``date_of_birth``, ``last_four_ssn`` and ``security_answer`` move into the
  contact ``attributes`` document under a ``legacy_verification`` key. The data
  is preserved, but it stops being a first-class field on a calling platform and
  is excluded from list responses.
* ``schedule_history`` is not migrated: no model or route has referenced it.

Revision ID: 0001_baseline
Revises:
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


#: Tables carried over from the pre-Alembic schema.
LEGACY_TABLES = (
    "users",
    "tenants",
    "customers",
    "campaigns",
    "campaign_leads",
    "twilio_phone_numbers",
    "user_settings",
    "wallets",
    "transactions",
    "audit_logs",
    "refresh_tokens",
    "password_reset_tokens",
    "api_keys",
    "queues",
    "call_transfer_logs",
    "supervisor_sessions",
)

#: Provider call-id shape. Anything else in ``vapi_call_id`` was minted locally.
_UUID_RE = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


def _existing_tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _rename_legacy(bind) -> set[str]:
    """Move the pre-Alembic tables aside, keeping their rows.

    PostgreSQL does not rename a table's indexes with it, so the old indexes
    would still occupy the names the new schema needs. The legacy tables are
    read-only staging for the duration of this migration, so their secondary
    indexes are dropped; primary keys are left intact for the copy joins.
    """
    present = _existing_tables(bind)
    inspector = sa.inspect(bind)
    renamed = set()
    for table in LEGACY_TABLES:
        if table not in present:
            continue
        # Unique constraints own their backing index, so they go first.
        for constraint in inspector.get_unique_constraints(table):
            name = constraint.get("name")
            if name:
                op.execute(
                    sa.text(f'ALTER TABLE "{table}" DROP CONSTRAINT IF EXISTS "{name}"')
                )
        for index in inspector.get_indexes(table):
            name = index.get("name")
            if name:
                op.execute(sa.text(f'DROP INDEX IF EXISTS "{name}"'))
        op.rename_table(table, f"legacy_{table}")
        renamed.add(table)
    return renamed


def _create_new_schema() -> None:
        op.create_table('tenants',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('slug', sa.String(length=64), nullable=False),
        sa.Column('status', sa.Enum('ACTIVE', 'SUSPENDED', name='tenantstatus', native_enum=False, length=32), server_default='active', nullable=False),
        sa.Column('white_label_config', postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), 'sqlite'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_tenants'))
        )
        op.create_index(op.f('ix_tenants_created_at'), 'tenants', ['created_at'], unique=False)
        op.create_index(op.f('ix_tenants_slug'), 'tenants', ['slug'], unique=True)
        op.create_table('customers',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('external_id', sa.String(length=255), nullable=False),
        sa.Column('first_name', sa.String(length=255), server_default='', nullable=False),
        sa.Column('last_name', sa.String(length=255), server_default='', nullable=False),
        sa.Column('phone_raw', sa.String(length=64), server_default='', nullable=False),
        sa.Column('phone_e164', sa.String(length=20), nullable=True),
        sa.Column('phone_country', sa.String(length=2), nullable=True),
        sa.Column('phone_type', sa.String(length=16), nullable=True),
        sa.Column('email', sa.String(length=255), nullable=True),
        sa.Column('address', sa.Text(), nullable=True),
        sa.Column('timezone', sa.String(length=64), nullable=True),
        sa.Column('status', sa.String(length=64), server_default='new', nullable=False),
        sa.Column('attributes', postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), 'sqlite'), nullable=True),
        sa.Column('source', sa.String(length=32), server_default='manual', nullable=False),
        sa.Column('last_contacted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_customers_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_customers')),
        sa.UniqueConstraint('tenant_id', 'external_id', name='uq_customers_tenant_id_external_id')
        )
        op.create_index(op.f('ix_customers_created_at'), 'customers', ['created_at'], unique=False)
        op.create_index(op.f('ix_customers_tenant_id'), 'customers', ['tenant_id'], unique=False)
        op.create_index('ix_customers_tenant_id_phone_e164', 'customers', ['tenant_id', 'phone_e164'], unique=False)
        op.create_index('ix_customers_tenant_id_status', 'customers', ['tenant_id', 'status'], unique=False)
        op.create_table('queues',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('provider_queue_name', sa.String(length=128), nullable=True),
        sa.Column('priority', sa.Integer(), server_default='1', nullable=False),
        sa.Column('strategy', sa.String(length=32), server_default='round_robin', nullable=False),
        sa.Column('overflow_target', sa.String(length=255), nullable=True),
        sa.Column('max_wait_seconds', sa.Integer(), server_default='300', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_queues_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_queues'))
        )
        op.create_index(op.f('ix_queues_created_at'), 'queues', ['created_at'], unique=False)
        op.create_index(op.f('ix_queues_tenant_id'), 'queues', ['tenant_id'], unique=False)
        op.create_index('ix_queues_tenant_id_name', 'queues', ['tenant_id', 'name'], unique=True)
        op.create_table('tenant_settings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('voice_ai_provider', sa.String(length=32), server_default='', nullable=False),
        sa.Column('ai_agent_prompt', sa.Text(), server_default='', nullable=False),
        sa.Column('vapi_api_key', sa.Text(), server_default='', nullable=False),
        sa.Column('vapi_assistant_id', sa.String(length=255), server_default='', nullable=False),
        sa.Column('vapi_phone_number_id', sa.String(length=255), server_default='', nullable=False),
        sa.Column('crm_endpoint', sa.String(length=512), server_default='', nullable=False),
        sa.Column('crm_api_key', sa.Text(), server_default='', nullable=False),
        sa.Column('webhook_url', sa.String(length=512), server_default='', nullable=False),
        sa.Column('webhook_secret', sa.Text(), server_default='', nullable=False),
        sa.Column('chatwoot_url', sa.String(length=512), server_default='', nullable=False),
        sa.Column('chatwoot_account_id', sa.String(length=100), server_default='', nullable=False),
        sa.Column('chatwoot_access_token', sa.Text(), server_default='', nullable=False),
        sa.Column('chatwoot_webhook_secret', sa.Text(), server_default='', nullable=False),
        sa.Column('auto_rotation_enabled', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('min_health_threshold', sa.Integer(), server_default='40', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_tenant_settings_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_tenant_settings'))
        )
        op.create_index(op.f('ix_tenant_settings_created_at'), 'tenant_settings', ['created_at'], unique=False)
        op.create_index(op.f('ix_tenant_settings_tenant_id'), 'tenant_settings', ['tenant_id'], unique=True)
        op.create_table('users',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('email', sa.String(length=255), nullable=False),
        sa.Column('password_hash', sa.String(length=255), nullable=False),
        sa.Column('full_name', sa.String(length=255), nullable=True),
        sa.Column('role', sa.Enum('AGENT', 'SUPERVISOR', 'ADMIN', name='role', native_enum=False, length=32), server_default='agent', nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_users_tenant_id_tenants'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_users'))
        )
        op.create_index(op.f('ix_users_created_at'), 'users', ['created_at'], unique=False)
        op.create_index(op.f('ix_users_email'), 'users', ['email'], unique=True)
        op.create_index(op.f('ix_users_tenant_id'), 'users', ['tenant_id'], unique=False)
        op.create_index('ix_users_tenant_id_role', 'users', ['tenant_id', 'role'], unique=False)
        op.create_table('api_keys',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('key_hash', sa.String(length=64), nullable=False),
        sa.Column('key_prefix', sa.String(length=16), nullable=False),
        sa.Column('scopes', postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), 'sqlite'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('is_active', sa.Boolean(), server_default='true', nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_api_keys_tenant_id_tenants'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_api_keys_user_id_users'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_api_keys'))
        )
        op.create_index(op.f('ix_api_keys_key_hash'), 'api_keys', ['key_hash'], unique=True)
        op.create_index(op.f('ix_api_keys_tenant_id'), 'api_keys', ['tenant_id'], unique=False)
        op.create_index('ix_api_keys_tenant_id_is_active', 'api_keys', ['tenant_id', 'is_active'], unique=False)
        op.create_index(op.f('ix_api_keys_user_id'), 'api_keys', ['user_id'], unique=False)
        op.create_table('audit_logs',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('actor_user_id', sa.Integer(), nullable=True),
        sa.Column('action', sa.String(length=128), nullable=False),
        sa.Column('entity_type', sa.String(length=64), nullable=True),
        sa.Column('entity_id', sa.String(length=128), nullable=True),
        sa.Column('detail', postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), 'sqlite'), nullable=True),
        sa.Column('ip_address', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['actor_user_id'], ['users.id'], name=op.f('fk_audit_logs_actor_user_id_users'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_audit_logs_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_audit_logs'))
        )
        op.create_index(op.f('ix_audit_logs_actor_user_id'), 'audit_logs', ['actor_user_id'], unique=False)
        op.create_index(op.f('ix_audit_logs_tenant_id'), 'audit_logs', ['tenant_id'], unique=False)
        op.create_index('ix_audit_logs_tenant_id_action', 'audit_logs', ['tenant_id', 'action'], unique=False)
        op.create_index('ix_audit_logs_tenant_id_created_at', 'audit_logs', ['tenant_id', 'created_at'], unique=False)
        op.create_table('call_transfer_logs',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('provider_call_sid', sa.String(length=128), nullable=False),
        sa.Column('from_user_id', sa.Integer(), nullable=False),
        sa.Column('to_user_id', sa.Integer(), nullable=True),
        sa.Column('to_queue_id', sa.Integer(), nullable=True),
        sa.Column('to_phone_e164', sa.String(length=20), nullable=True),
        sa.Column('transfer_type', sa.Enum('BLIND', 'WARM', 'QUEUE', name='transfertype', native_enum=False, length=32), nullable=False),
        sa.Column('status', sa.Enum('INITIATED', 'CONSULTING', 'BRIDGED', 'CANCELLED', 'FAILED', name='transferstatus', native_enum=False, length=32), server_default='initiated', nullable=False),
        sa.Column('conference_name', sa.String(length=128), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('failure_reason', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['from_user_id'], ['users.id'], name=op.f('fk_call_transfer_logs_from_user_id_users'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_call_transfer_logs_tenant_id_tenants'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['to_queue_id'], ['queues.id'], name=op.f('fk_call_transfer_logs_to_queue_id_queues'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['to_user_id'], ['users.id'], name=op.f('fk_call_transfer_logs_to_user_id_users'), ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_call_transfer_logs'))
        )
        op.create_index(op.f('ix_call_transfer_logs_provider_call_sid'), 'call_transfer_logs', ['provider_call_sid'], unique=False)
        op.create_index(op.f('ix_call_transfer_logs_tenant_id'), 'call_transfer_logs', ['tenant_id'], unique=False)
        op.create_index('ix_call_transfer_logs_tenant_id_created_at', 'call_transfer_logs', ['tenant_id', 'created_at'], unique=False)
        op.create_table('campaigns',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('created_by_user_id', sa.Integer(), nullable=True),
        sa.Column('status', sa.Enum('DRAFT', 'RUNNING', 'PAUSED', 'COMPLETED', 'ARCHIVED', name='campaignstatus', native_enum=False, length=32), server_default='draft', nullable=False),
        sa.Column('provider', sa.Enum('VAPI', 'SIGNALWIRE', 'TWILIO', 'TELNYX', name='provider', native_enum=False, length=32), nullable=False),
        sa.Column('voice_agent_id', sa.String(length=255), nullable=True),
        sa.Column('agent_prompt', sa.Text(), nullable=True),
        sa.Column('max_concurrent_calls', sa.Integer(), server_default='5', nullable=False),
        sa.Column('calls_per_minute', sa.Integer(), server_default='20', nullable=False),
        sa.Column('max_attempts', sa.Integer(), server_default='3', nullable=False),
        sa.Column('retry_backoff_minutes', sa.Integer(), server_default='60', nullable=False),
        sa.Column('calling_window_start', sa.Time(), server_default='09:00:00', nullable=False),
        sa.Column('calling_window_end', sa.Time(), server_default='20:00:00', nullable=False),
        sa.Column('calling_days', postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), 'sqlite'), nullable=True),
        sa.Column('default_timezone', sa.String(length=64), server_default='UTC', nullable=False),
        sa.Column('starts_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('ends_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('max_attempts >= 1 AND max_attempts <= 10', name=op.f('ck_campaigns_max_attempts_range')),
        sa.CheckConstraint('max_concurrent_calls >= 1 AND max_concurrent_calls <= 200', name=op.f('ck_campaigns_max_concurrent_calls_range')),
        sa.ForeignKeyConstraint(['created_by_user_id'], ['users.id'], name=op.f('fk_campaigns_created_by_user_id_users'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_campaigns_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_campaigns')),
        sa.UniqueConstraint('tenant_id', 'name', name='uq_campaigns_tenant_id_name')
        )
        op.create_index(op.f('ix_campaigns_created_at'), 'campaigns', ['created_at'], unique=False)
        op.create_index(op.f('ix_campaigns_tenant_id'), 'campaigns', ['tenant_id'], unique=False)
        op.create_index('ix_campaigns_tenant_id_status', 'campaigns', ['tenant_id', 'status'], unique=False)
        op.create_table('password_reset_tokens',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('requested_ip', sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_password_reset_tokens_user_id_users'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_password_reset_tokens'))
        )
        op.create_index(op.f('ix_password_reset_tokens_token_hash'), 'password_reset_tokens', ['token_hash'], unique=True)
        op.create_index(op.f('ix_password_reset_tokens_user_id'), 'password_reset_tokens', ['user_id'], unique=False)
        op.create_table('phone_numbers',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('provider', sa.Enum('VAPI', 'SIGNALWIRE', 'TWILIO', 'TELNYX', name='provider', native_enum=False, length=32), nullable=False),
        sa.Column('provider_sid', sa.String(length=128), nullable=True),
        sa.Column('phone_number', sa.String(length=20), nullable=False),
        sa.Column('friendly_name', sa.String(length=255), nullable=True),
        sa.Column('locality', sa.String(length=128), nullable=True),
        sa.Column('region', sa.String(length=128), nullable=True),
        sa.Column('country', sa.String(length=2), nullable=True),
        sa.Column('capabilities', postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), 'sqlite'), nullable=True),
        sa.Column('assigned_to_user_id', sa.Integer(), nullable=True),
        sa.Column('assignment_type', sa.String(length=32), nullable=True),
        sa.Column('status', sa.Enum('ACTIVE', 'RETIRED', 'RELEASED', name='numberstatus', native_enum=False, length=32), server_default='active', nullable=False),
        sa.Column('is_spare', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('health_score', sa.Integer(), nullable=True),
        sa.Column('health_status', sa.Enum('HEALTHY', 'WARNING', 'HIGH_RISK', 'FLAGGED', 'RETIRED', 'UNKNOWN', name='healthstatus', native_enum=False, length=32), server_default='unknown', nullable=False),
        sa.Column('answer_rate', sa.Float(), nullable=True),
        sa.Column('scored_attempts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('spam_complaints', sa.Integer(), server_default='0', nullable=False),
        sa.Column('carrier_block_events', sa.Integer(), server_default='0', nullable=False),
        sa.Column('health_evaluated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('attestation', sa.Enum('A', 'B', 'C', 'UNKNOWN', name='attestation', native_enum=False, length=16), server_default='unknown', nullable=False),
        sa.Column('attestation_source', sa.String(length=64), nullable=True),
        sa.Column('attestation_checked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_rotated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('released_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('replaced_by_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['assigned_to_user_id'], ['users.id'], name=op.f('fk_phone_numbers_assigned_to_user_id_users'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['replaced_by_id'], ['phone_numbers.id'], name=op.f('fk_phone_numbers_replaced_by_id_phone_numbers'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_phone_numbers_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_phone_numbers'))
        )
        op.create_index(op.f('ix_phone_numbers_created_at'), 'phone_numbers', ['created_at'], unique=False)
        op.create_index(op.f('ix_phone_numbers_phone_number'), 'phone_numbers', ['phone_number'], unique=True)
        op.create_index(op.f('ix_phone_numbers_provider_sid'), 'phone_numbers', ['provider_sid'], unique=False)
        op.create_index(op.f('ix_phone_numbers_tenant_id'), 'phone_numbers', ['tenant_id'], unique=False)
        op.create_index('ix_phone_numbers_tenant_id_assigned_to_user_id', 'phone_numbers', ['tenant_id', 'assigned_to_user_id'], unique=False)
        op.create_index('ix_phone_numbers_tenant_id_provider_is_spare', 'phone_numbers', ['tenant_id', 'provider', 'is_spare'], unique=False)
        op.create_index('ix_phone_numbers_tenant_id_status', 'phone_numbers', ['tenant_id', 'status'], unique=False)
        op.create_table('refresh_tokens',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('family_id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('rotated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('user_agent', sa.String(length=255), nullable=True),
        sa.Column('ip_address', sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_refresh_tokens_user_id_users'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_refresh_tokens'))
        )
        op.create_index('ix_refresh_tokens_family_id', 'refresh_tokens', ['family_id'], unique=False)
        op.create_index(op.f('ix_refresh_tokens_token_hash'), 'refresh_tokens', ['token_hash'], unique=True)
        op.create_index(op.f('ix_refresh_tokens_user_id'), 'refresh_tokens', ['user_id'], unique=False)
        op.create_index('ix_refresh_tokens_user_id_revoked_at', 'refresh_tokens', ['user_id', 'revoked_at'], unique=False)
        op.create_table('supervisor_sessions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('supervisor_user_id', sa.Integer(), nullable=False),
        sa.Column('agent_user_id', sa.Integer(), nullable=True),
        sa.Column('provider_call_sid', sa.String(length=128), nullable=False),
        sa.Column('conference_name', sa.String(length=128), nullable=True),
        sa.Column('supervisor_call_sid', sa.String(length=128), nullable=True),
        sa.Column('mode', sa.Enum('LISTEN', 'WHISPER', 'BARGE', 'TAKEOVER', name='supervisormode', native_enum=False, length=32), nullable=False),
        sa.Column('status', sa.Enum('REQUESTED', 'ACTIVE', 'ENDED', 'FAILED', name='supervisorsessionstatus', native_enum=False, length=32), server_default='requested', nullable=False),
        sa.Column('failure_reason', sa.String(length=255), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['agent_user_id'], ['users.id'], name=op.f('fk_supervisor_sessions_agent_user_id_users'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['supervisor_user_id'], ['users.id'], name=op.f('fk_supervisor_sessions_supervisor_user_id_users'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_supervisor_sessions_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_supervisor_sessions'))
        )
        op.create_index(op.f('ix_supervisor_sessions_provider_call_sid'), 'supervisor_sessions', ['provider_call_sid'], unique=False)
        op.create_index(op.f('ix_supervisor_sessions_supervisor_user_id'), 'supervisor_sessions', ['supervisor_user_id'], unique=False)
        op.create_index(op.f('ix_supervisor_sessions_tenant_id'), 'supervisor_sessions', ['tenant_id'], unique=False)
        op.create_index('ix_supervisor_sessions_tenant_id_status', 'supervisor_sessions', ['tenant_id', 'status'], unique=False)
        op.create_table('suppressions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('phone_e164', sa.String(length=20), nullable=False),
        sa.Column('reason', sa.Enum('DO_NOT_CALL', 'OPT_OUT', 'COMPLAINT', 'INVALID', 'MANUAL', name='suppressionreason', native_enum=False, length=32), server_default='manual', nullable=False),
        sa.Column('note', sa.String(length=255), nullable=True),
        sa.Column('created_by_user_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['created_by_user_id'], ['users.id'], name=op.f('fk_suppressions_created_by_user_id_users'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_suppressions_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_suppressions')),
        sa.UniqueConstraint('tenant_id', 'phone_e164', name='uq_suppressions_tenant_id_phone_e164')
        )
        op.create_index(op.f('ix_suppressions_phone_e164'), 'suppressions', ['phone_e164'], unique=False)
        op.create_index(op.f('ix_suppressions_tenant_id'), 'suppressions', ['tenant_id'], unique=False)
        op.create_table('wallets',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('balance', sa.Numeric(precision=14, scale=4), server_default='0', nullable=False),
        sa.Column('currency', sa.String(length=3), server_default='AUD', nullable=False),
        sa.Column('version', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('balance >= 0', name=op.f('ck_wallets_balance_non_negative')),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_wallets_tenant_id_tenants'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_wallets_user_id_users'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_wallets')),
        sa.UniqueConstraint('tenant_id', 'user_id', name='uq_wallets_tenant_id_user_id')
        )
        op.create_index(op.f('ix_wallets_created_at'), 'wallets', ['created_at'], unique=False)
        op.create_index(op.f('ix_wallets_tenant_id'), 'wallets', ['tenant_id'], unique=False)
        op.create_index(op.f('ix_wallets_user_id'), 'wallets', ['user_id'], unique=False)
        op.create_table('campaign_leads',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('campaign_id', sa.Integer(), nullable=False),
        sa.Column('customer_id', sa.Integer(), nullable=False),
        sa.Column('status', sa.Enum('PENDING', 'QUEUED', 'DIALING', 'COMPLETED', 'FAILED', 'SUPPRESSED', 'EXHAUSTED', 'CANCELLED', name='leadstatus', native_enum=False, length=32), server_default='pending', nullable=False),
        sa.Column('attempt_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_outcome', sa.Enum('ANSWERED_HUMAN', 'VOICEMAIL', 'NO_ANSWER', 'BUSY', 'REJECTED', 'INVALID_NUMBER', 'CARRIER_BLOCKED', 'PROVIDER_ERROR', 'CANCELLED', 'UNKNOWN', name='calloutcome', native_enum=False, length=32), nullable=True),
        sa.Column('status_reason', sa.String(length=255), nullable=True),
        sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('claimed_by', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('attempt_count >= 0', name=op.f('ck_campaign_leads_attempt_count_non_negative')),
        sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], name=op.f('fk_campaign_leads_campaign_id_campaigns'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['customer_id'], ['customers.id'], name=op.f('fk_campaign_leads_customer_id_customers'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_campaign_leads_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_campaign_leads')),
        sa.UniqueConstraint('campaign_id', 'customer_id', name='uq_campaign_leads_campaign_id_customer_id')
        )
        op.create_index(op.f('ix_campaign_leads_campaign_id'), 'campaign_leads', ['campaign_id'], unique=False)
        op.create_index('ix_campaign_leads_campaign_id_status_next_attempt_at', 'campaign_leads', ['campaign_id', 'status', 'next_attempt_at'], unique=False)
        op.create_index(op.f('ix_campaign_leads_created_at'), 'campaign_leads', ['created_at'], unique=False)
        op.create_index(op.f('ix_campaign_leads_customer_id'), 'campaign_leads', ['customer_id'], unique=False)
        op.create_index(op.f('ix_campaign_leads_tenant_id'), 'campaign_leads', ['tenant_id'], unique=False)
        op.create_index('ix_campaign_leads_tenant_id_status', 'campaign_leads', ['tenant_id', 'status'], unique=False)
        op.create_table('calls',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('provider', sa.Enum('VAPI', 'SIGNALWIRE', 'TWILIO', 'TELNYX', name='provider', native_enum=False, length=32), nullable=False),
        sa.Column('provider_call_id', sa.String(length=128), nullable=True),
        sa.Column('direction', sa.Enum('OUTBOUND', 'INBOUND', name='calldirection', native_enum=False, length=16), server_default='outbound', nullable=False),
        sa.Column('campaign_id', sa.Integer(), nullable=True),
        sa.Column('lead_id', sa.Integer(), nullable=True),
        sa.Column('customer_id', sa.Integer(), nullable=True),
        sa.Column('initiated_by_user_id', sa.Integer(), nullable=True),
        sa.Column('from_number_id', sa.Integer(), nullable=True),
        sa.Column('from_number', sa.String(length=20), nullable=True),
        sa.Column('to_number', sa.String(length=20), nullable=False),
        sa.Column('status', sa.Enum('QUEUED', 'RINGING', 'IN_PROGRESS', 'COMPLETED', 'FAILED', 'CANCELLED', name='callstatus', native_enum=False, length=32), server_default='queued', nullable=False),
        sa.Column('outcome', sa.Enum('ANSWERED_HUMAN', 'VOICEMAIL', 'NO_ANSWER', 'BUSY', 'REJECTED', 'INVALID_NUMBER', 'CARRIER_BLOCKED', 'PROVIDER_ERROR', 'CANCELLED', 'UNKNOWN', name='calloutcome', native_enum=False, length=32), nullable=True),
        sa.Column('provider_ended_reason', sa.String(length=128), nullable=True),
        sa.Column('queued_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('answered_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('duration_seconds', sa.Integer(), nullable=True),
        sa.Column('recording_url', sa.Text(), nullable=True),
        sa.Column('transcript', sa.Text(), nullable=True),
        sa.Column('summary', sa.Text(), nullable=True),
        sa.Column('sentiment_score', sa.Float(), nullable=True),
        sa.Column('sentiment_label', sa.String(length=32), nullable=True),
        sa.Column('cost_credits', sa.Numeric(precision=14, scale=4), nullable=True),
        sa.Column('billed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('provider_payload', postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), 'sqlite'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('duration_seconds IS NULL OR duration_seconds >= 0', name=op.f('ck_calls_duration_non_negative')),
        sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], name=op.f('fk_calls_campaign_id_campaigns'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['customer_id'], ['customers.id'], name=op.f('fk_calls_customer_id_customers'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['from_number_id'], ['phone_numbers.id'], name=op.f('fk_calls_from_number_id_phone_numbers'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['initiated_by_user_id'], ['users.id'], name=op.f('fk_calls_initiated_by_user_id_users'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['lead_id'], ['campaign_leads.id'], name=op.f('fk_calls_lead_id_campaign_leads'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_calls_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_calls')),
        sa.UniqueConstraint('provider', 'provider_call_id', name='uq_calls_provider_provider_call_id')
        )
        op.create_index(op.f('ix_calls_campaign_id'), 'calls', ['campaign_id'], unique=False)
        op.create_index('ix_calls_campaign_id_outcome', 'calls', ['campaign_id', 'outcome'], unique=False)
        op.create_index(op.f('ix_calls_created_at'), 'calls', ['created_at'], unique=False)
        op.create_index(op.f('ix_calls_customer_id'), 'calls', ['customer_id'], unique=False)
        op.create_index('ix_calls_from_number_id_ended_at', 'calls', ['from_number_id', 'ended_at'], unique=False)
        op.create_index(op.f('ix_calls_lead_id'), 'calls', ['lead_id'], unique=False)
        op.create_index(op.f('ix_calls_provider_call_id'), 'calls', ['provider_call_id'], unique=False)
        op.create_index(op.f('ix_calls_tenant_id'), 'calls', ['tenant_id'], unique=False)
        op.create_index('ix_calls_tenant_id_created_at', 'calls', ['tenant_id', 'created_at'], unique=False)
        op.create_index('ix_calls_tenant_id_status', 'calls', ['tenant_id', 'status'], unique=False)
        op.create_table('number_reputation_events',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('phone_number_id', sa.Integer(), nullable=False),
        sa.Column('event_type', sa.Enum('CALL_OUTCOME', 'SPAM_COMPLAINT', 'CARRIER_BLOCK', 'ATTESTATION_CHECK', 'MANUAL_FLAG', 'ROTATION', name='reputationeventtype', native_enum=False, length=32), nullable=False),
        sa.Column('source', sa.String(length=64), nullable=False),
        sa.Column('call_id', sa.Integer(), nullable=True),
        sa.Column('detail', postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), 'sqlite'), nullable=True),
        sa.Column('occurred_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['call_id'], ['calls.id'], name=op.f('fk_number_reputation_events_call_id_calls'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['phone_number_id'], ['phone_numbers.id'], name=op.f('fk_number_reputation_events_phone_number_id_phone_numbers'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_number_reputation_events_tenant_id_tenants'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_number_reputation_events'))
        )
        op.create_index('ix_number_reputation_events_phone_number_id_event_type', 'number_reputation_events', ['phone_number_id', 'event_type'], unique=False)
        op.create_index('ix_number_reputation_events_phone_number_id_occurred_at', 'number_reputation_events', ['phone_number_id', 'occurred_at'], unique=False)
        op.create_index(op.f('ix_number_reputation_events_tenant_id'), 'number_reputation_events', ['tenant_id'], unique=False)
        op.create_table('transactions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.Integer(), nullable=False),
        sa.Column('wallet_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('amount', sa.Numeric(precision=14, scale=4), nullable=False),
        sa.Column('balance_after', sa.Numeric(precision=14, scale=4), nullable=True),
        sa.Column('type', sa.Enum('TOPUP', 'USAGE', 'REFUND', 'ADJUSTMENT', name='transactiontype', native_enum=False, length=32), nullable=False),
        sa.Column('status', sa.Enum('PENDING', 'COMPLETED', 'FAILED', 'REVERSED', name='transactionstatus', native_enum=False, length=32), server_default='completed', nullable=False),
        sa.Column('description', sa.String(length=255), nullable=True),
        sa.Column('reference', sa.String(length=128), nullable=False),
        sa.Column('call_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['call_id'], ['calls.id'], name=op.f('fk_transactions_call_id_calls'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_transactions_tenant_id_tenants'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_transactions_user_id_users'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['wallet_id'], ['wallets.id'], name=op.f('fk_transactions_wallet_id_wallets'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_transactions')),
        sa.UniqueConstraint('wallet_id', 'reference', name='uq_transactions_wallet_id_reference')
        )
        op.create_index(op.f('ix_transactions_tenant_id'), 'transactions', ['tenant_id'], unique=False)
        op.create_index('ix_transactions_tenant_id_created_at', 'transactions', ['tenant_id', 'created_at'], unique=False)
        op.create_index(op.f('ix_transactions_user_id'), 'transactions', ['user_id'], unique=False)
        op.create_index(op.f('ix_transactions_wallet_id'), 'transactions', ['wallet_id'], unique=False)
        op.create_index('ix_transactions_wallet_id_created_at', 'transactions', ['wallet_id', 'created_at'], unique=False)


def upgrade() -> None:
    from app.db.data_migrations import baseline

    bind = op.get_bind()
    renamed = _rename_legacy(bind)
    _create_new_schema()
    if renamed:
        baseline.run(bind)


def downgrade() -> None:
    bind = op.get_bind()
    present = _existing_tables(bind)

    for table in (
        "number_reputation_events",
        "transactions",
        "wallets",
        "calls",
        "campaign_leads",
        "campaigns",
        "suppressions",
        "customers",
        "supervisor_sessions",
        "call_transfer_logs",
        "queues",
        "phone_numbers",
        "api_keys",
        "password_reset_tokens",
        "refresh_tokens",
        "audit_logs",
        "tenant_settings",
        "users",
        "tenants",
    ):
        if table in present:
            op.drop_table(table)

    present = _existing_tables(bind)
    for table in LEGACY_TABLES:
        if f"legacy_{table}" in present:
            op.rename_table(f"legacy_{table}", table)

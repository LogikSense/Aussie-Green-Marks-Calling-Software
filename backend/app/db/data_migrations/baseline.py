"""Data carry-over for the baseline migration.

Kept beside the migration rather than inside it so the transformations can be
read, reviewed and unit-tested on their own. Every function takes a live
connection and operates on the ``legacy_*`` tables left behind by the rename.

The guiding rule: preserve everything that was *measured*, discard everything
that was *asserted*. Fabricated defaults (an 85% answer rate nothing recorded,
an "A (Full)" attestation nothing checked, locally minted call ids) do not
survive; real rows, credentials, balances and transcripts all do.
"""
from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Optional

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from app.core.phone import normalise_phone
from app.core.security import encrypt_secret, is_encrypted
from app.providers.outcomes import classify

#: A provider-issued call id. The old public scheduling endpoint minted ids of
#: the form ``vapi_<hex>`` locally without ever contacting a provider; those
#: identify no real call and are not carried into ``calls``.
PROVIDER_CALL_ID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

DEFAULT_TENANT_ID = 1
DEFAULT_TENANT_NAME = "Default Organisation"
DEFAULT_TENANT_SLUG = "default"

#: Legacy contact columns that carry identity-verification data. Preserved
#: inside the contact ``attributes`` document instead of as first-class fields.
LEGACY_VERIFICATION_FIELDS = ("date_of_birth", "last_four_ssn", "security_answer")


# --------------------------------------------------------------------- helpers
def _rows(conn: Connection, sql: str, **params: Any) -> list[sa.Row]:
    return list(conn.execute(sa.text(sql), params))


def _table_exists(conn: Connection, name: str) -> bool:
    return name in set(sa.inspect(conn).get_table_names())


def _reset_sequence(conn: Connection, table: str, column: str = "id") -> None:
    """Move a serial sequence past the highest explicitly inserted id."""
    conn.execute(
        sa.text(
            f"""
            SELECT setval(
                pg_get_serial_sequence('{table}', '{column}'),
                COALESCE((SELECT MAX({column}) FROM {table}), 0) + 1,
                false
            )
            """
        )
    )


def _as_json(value: Any) -> Optional[dict]:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _clean(value: Any) -> str:
    return (str(value).strip() if value is not None else "")


def _encrypt_if_needed(value: Any) -> str:
    text = _clean(value)
    if not text:
        return ""
    return text if is_encrypted(text) else encrypt_secret(text)


# ----------------------------------------------------------------------- steps
def migrate_tenants(conn: Connection) -> dict[int, int]:
    """Ensure every legacy ``tenant_id`` resolves to a real tenant row."""
    legacy_ids: set[int] = set()
    for table in ("users", "customers", "campaigns", "twilio_phone_numbers", "queues"):
        if _table_exists(conn, f"legacy_{table}"):
            legacy_ids.update(
                row[0]
                for row in _rows(
                    conn, f"SELECT DISTINCT tenant_id FROM legacy_{table} WHERE tenant_id IS NOT NULL"
                )
            )
    legacy_ids.add(DEFAULT_TENANT_ID)

    existing_names = {
        row[0]: row[1]
        for row in (
            _rows(conn, "SELECT id, name FROM legacy_tenants")
            if _table_exists(conn, "legacy_tenants")
            else []
        )
    }

    for tenant_id in sorted(legacy_ids):
        name = existing_names.get(tenant_id) or (
            DEFAULT_TENANT_NAME if tenant_id == DEFAULT_TENANT_ID else f"Organisation {tenant_id}"
        )
        slug = DEFAULT_TENANT_SLUG if tenant_id == DEFAULT_TENANT_ID else f"org-{tenant_id}"
        conn.execute(
            sa.text(
                """
                INSERT INTO tenants (id, name, slug, status, created_at, updated_at)
                VALUES (:id, :name, :slug, 'active', now(), now())
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": tenant_id, "name": name, "slug": slug},
        )
    _reset_sequence(conn, "tenants")
    return {tenant_id: tenant_id for tenant_id in legacy_ids}


def migrate_users(conn: Connection) -> None:
    """Copy users, then give each tenant exactly one administrator.

    Roles were declared but never enforced, so every existing account had de
    facto admin access. Promoting the earliest account per tenant preserves an
    administrator without granting one to everybody.
    """
    if not _table_exists(conn, "legacy_users"):
        return
    conn.execute(
        sa.text(
            """
            INSERT INTO users (
                id, tenant_id, email, password_hash, full_name, role,
                is_active, created_at, updated_at
            )
            SELECT
                id,
                COALESCE(tenant_id, :default_tenant),
                LOWER(TRIM(email)),
                password_hash,
                full_name,
                CASE LOWER(COALESCE(role, 'agent'))
                    WHEN 'admin' THEN 'admin'
                    WHEN 'supervisor' THEN 'supervisor'
                    ELSE 'agent'
                END,
                COALESCE(is_active, true),
                COALESCE(created_at, now()),
                COALESCE(created_at, now())
            FROM legacy_users
            """
        ),
        {"default_tenant": DEFAULT_TENANT_ID},
    )
    conn.execute(
        sa.text(
            """
            UPDATE users SET role = 'admin'
            WHERE id IN (
                SELECT MIN(id) FROM users GROUP BY tenant_id
            )
            """
        )
    )
    _reset_sequence(conn, "users")


def migrate_tenant_settings(conn: Connection) -> None:
    """Fold per-user integration settings up to the organisation, encrypting
    every credential on the way."""
    if not _table_exists(conn, "legacy_user_settings"):
        return

    rows = _rows(
        conn,
        """
        SELECT s.*, COALESCE(u.tenant_id, :default_tenant) AS resolved_tenant_id
        FROM legacy_user_settings s
        LEFT JOIN legacy_users u ON u.id = s.user_id
        ORDER BY s.user_id ASC
        """,
        default_tenant=DEFAULT_TENANT_ID,
    )

    seen: set[int] = set()
    for row in rows:
        tenant_id = row.resolved_tenant_id
        if tenant_id in seen:
            # One settings document per organisation; the earliest user's
            # configuration wins and the rest are left in the legacy table.
            continue
        seen.add(tenant_id)
        conn.execute(
            sa.text(
                """
                INSERT INTO tenant_settings (
                    tenant_id, voice_ai_provider, ai_agent_prompt,
                    vapi_api_key, vapi_assistant_id, vapi_phone_number_id,
                    crm_endpoint, crm_api_key,
                    webhook_url, webhook_secret,
                    chatwoot_url, chatwoot_account_id, chatwoot_access_token,
                    chatwoot_webhook_secret,
                    auto_rotation_enabled, min_health_threshold,
                    created_at, updated_at
                ) VALUES (
                    :tenant_id, :voice_ai_provider, :ai_agent_prompt,
                    :vapi_api_key, :vapi_assistant_id, :vapi_phone_number_id,
                    :crm_endpoint, :crm_api_key,
                    :webhook_url, '',
                    :chatwoot_url, :chatwoot_account_id, :chatwoot_access_token,
                    '',
                    :auto_rotation_enabled, :min_health_threshold,
                    now(), now()
                )
                ON CONFLICT (tenant_id) DO NOTHING
                """
            ),
            {
                "tenant_id": tenant_id,
                "voice_ai_provider": _clean(row.voice_ai_provider).lower(),
                "ai_agent_prompt": _clean(row.ai_agent_prompt),
                "vapi_api_key": _encrypt_if_needed(row.vapi_api_key),
                "vapi_assistant_id": _clean(row.vapi_assistant_id),
                "vapi_phone_number_id": _clean(row.vapi_phone_number_id),
                "crm_endpoint": _clean(row.crm_endpoint),
                "crm_api_key": _encrypt_if_needed(row.crm_api_key),
                "webhook_url": _clean(row.webhook_url),
                "chatwoot_url": _clean(row.chatwoot_url),
                "chatwoot_account_id": _clean(row.chatwoot_account_id),
                "chatwoot_access_token": _encrypt_if_needed(row.chatwoot_access_token),
                "auto_rotation_enabled": bool(row.auto_rotation_enabled)
                if row.auto_rotation_enabled is not None
                else True,
                "min_health_threshold": row.min_health_threshold or 40,
            },
        )


def _tenant_default_regions(conn: Connection) -> dict[int, str]:
    """Infer each tenant's dialling region from the numbers they actually own.

    Contacts imported in national format ("0406 511 984") carry no country of
    their own. Rather than assuming one — the previous code assumed +1 — the
    region is taken from the tenant's own caller-ID inventory, which is real
    evidence of where that organisation calls from. A tenant with numbers in
    more than one country gets no default, and its national-format contacts
    stay unparsed until a country is supplied explicitly.
    """
    if not _table_exists(conn, "legacy_twilio_phone_numbers"):
        return {}
    regions: dict[int, set[str]] = {}
    for row in _rows(
        conn,
        "SELECT tenant_id, phone_number FROM legacy_twilio_phone_numbers "
        "WHERE phone_number IS NOT NULL",
    ):
        parsed = normalise_phone(row.phone_number)
        if parsed.country:
            regions.setdefault(row.tenant_id or DEFAULT_TENANT_ID, set()).add(parsed.country)
    return {
        tenant_id: next(iter(countries))
        for tenant_id, countries in regions.items()
        if len(countries) == 1
    }


def migrate_customers(conn: Connection) -> dict[tuple[int, str], int]:
    """Copy contacts, normalising phone numbers to E.164 and moving legacy
    identity-verification fields into the attributes document.

    Returns a ``(tenant_id, external_id) -> customers.id`` map used to rebuild
    campaign membership, which previously joined on a free-text string.
    """
    if not _table_exists(conn, "legacy_customers"):
        return {}

    default_regions = _tenant_default_regions(conn)
    mapping: dict[tuple[int, str], int] = {}
    for row in _rows(conn, "SELECT * FROM legacy_customers ORDER BY id ASC"):
        tenant_id = row.tenant_id or DEFAULT_TENANT_ID
        external_id = _clean(row.customer_id)
        if not external_id:
            continue

        attributes = _as_json(row.metadata) or {}
        verification = {
            field: _clean(getattr(row, field, None))
            for field in LEGACY_VERIFICATION_FIELDS
            if _clean(getattr(row, field, None))
        }
        if verification:
            attributes["legacy_verification"] = verification
        if _clean(row.import_date):
            attributes.setdefault("legacy_import_date", _clean(row.import_date))
        if row.previous_attempts:
            attributes.setdefault("legacy_previous_attempts", int(row.previous_attempts))

        parsed = normalise_phone(row.phone, default_regions.get(tenant_id))
        conn.execute(
            sa.text(
                """
                INSERT INTO customers (
                    id, tenant_id, external_id, first_name, last_name,
                    phone_raw, phone_e164, phone_country, phone_type,
                    email, address, status, attributes, source,
                    last_contacted_at, created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, :external_id, :first_name, :last_name,
                    :phone_raw, :phone_e164, :phone_country, :phone_type,
                    :email, :address, :status, CAST(:attributes AS jsonb), :source,
                    NULL, :created_at, :created_at
                )
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "id": row.id,
                "tenant_id": tenant_id,
                "external_id": external_id,
                "first_name": _clean(row.first_name),
                "last_name": _clean(row.last_name),
                "phone_raw": _clean(row.phone)[:64],
                "phone_e164": parsed.e164,
                "phone_country": parsed.country,
                "phone_type": parsed.number_type,
                "email": _clean(row.email) or None,
                "address": _clean(row.address) or None,
                "status": _clean(row.status) or "new",
                "attributes": json.dumps(attributes) if attributes else None,
                "source": "import",
                "created_at": row.created_at or datetime.now(timezone.utc),
            },
        )
        mapping[(tenant_id, external_id)] = row.id

    _reset_sequence(conn, "customers")
    return mapping


def migrate_campaigns(conn: Connection) -> None:
    """Copy campaigns as paused.

    No dialer existed, so no campaign was ever actually running. Carrying the
    old ``active`` status forward would let the new dialer start calling real
    contacts the moment it is enabled, with no operator decision in between.
    """
    if not _table_exists(conn, "legacy_campaigns"):
        return

    provider_by_tenant = {
        row[0]: (_clean(row[1]).lower() or "vapi")
        for row in _rows(conn, "SELECT tenant_id, voice_ai_provider FROM tenant_settings")
    }

    for row in _rows(conn, "SELECT * FROM legacy_campaigns ORDER BY id ASC"):
        tenant_id = row.tenant_id or DEFAULT_TENANT_ID
        provider = provider_by_tenant.get(tenant_id, "vapi")
        if provider not in {"vapi", "signalwire", "twilio", "telnyx"}:
            provider = "vapi"
        conn.execute(
            sa.text(
                """
                INSERT INTO campaigns (
                    id, tenant_id, name, description, created_by_user_id, status,
                    provider, voice_agent_id, agent_prompt,
                    max_concurrent_calls, calls_per_minute, max_attempts,
                    retry_backoff_minutes, calling_window_start, calling_window_end,
                    calling_days, default_timezone, created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, :name, :description, NULL, 'paused',
                    :provider, :voice_agent_id, NULL,
                    5, 20, 3,
                    60, '09:00:00', '20:00:00',
                    CAST(:calling_days AS jsonb), 'UTC', :created_at, :created_at
                )
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "id": row.id,
                "tenant_id": tenant_id,
                "name": _clean(row.name) or f"Campaign {row.id}",
                "description": _clean(row.description) or None,
                "provider": provider,
                "voice_agent_id": _clean(row.vapi_assistant_id) or None,
                "calling_days": json.dumps([1, 2, 3, 4, 5]),
                "created_at": row.created_at or datetime.now(timezone.utc),
            },
        )
    _reset_sequence(conn, "campaigns")


def migrate_leads_and_calls(conn: Connection, customer_map: dict[tuple[int, str], int]) -> None:
    """Split the old ``campaign_leads`` row into a lead and its call attempts.

    The old table conflated campaign membership with a single provider call and
    a JSON snapshot. Membership becomes ``campaign_leads``; each real provider
    call becomes a row in ``calls``, which is what makes per-number answer rate
    and cost reconciliation computable.
    """
    if not _table_exists(conn, "legacy_campaign_leads"):
        return

    campaign_tenants = {
        row[0]: row[1] for row in _rows(conn, "SELECT id, tenant_id FROM campaigns")
    }

    for row in _rows(conn, "SELECT * FROM legacy_campaign_leads ORDER BY id ASC"):
        tenant_id = campaign_tenants.get(row.campaign_id)
        if tenant_id is None:
            # Leads written with campaign_id = 0 by the old public scheduling
            # endpoint reference a campaign that never existed.
            continue

        customer_id = customer_map.get((tenant_id, _clean(row.customer_id)))
        if customer_id is None:
            continue

        payload = _as_json(row.result) or {}
        provider_call_id = _clean(row.vapi_call_id)
        has_real_call = bool(PROVIDER_CALL_ID.match(provider_call_id))

        outcome, status = _derive_outcome(payload, _clean(row.status))
        lead_status = "completed" if has_real_call and status == "completed" else "pending"

        result = conn.execute(
            sa.text(
                """
                INSERT INTO campaign_leads (
                    tenant_id, campaign_id, customer_id, status, attempt_count,
                    next_attempt_at, last_attempt_at, last_outcome, status_reason,
                    created_at, updated_at
                ) VALUES (
                    :tenant_id, :campaign_id, :customer_id, :status, :attempt_count,
                    NULL, :last_attempt_at, :last_outcome, :status_reason,
                    :created_at, :created_at
                )
                ON CONFLICT (campaign_id, customer_id) DO NOTHING
                RETURNING id
                """
            ),
            {
                "tenant_id": tenant_id,
                "campaign_id": row.campaign_id,
                "customer_id": customer_id,
                "status": lead_status,
                "attempt_count": 1 if has_real_call else 0,
                "last_attempt_at": row.created_at if has_real_call else None,
                "last_outcome": outcome if has_real_call else None,
                "status_reason": None if has_real_call else "Migrated without a provider call",
                "created_at": row.created_at or datetime.now(timezone.utc),
            },
        ).first()

        if not has_real_call:
            continue

        lead_id = result[0] if result else None
        artifacts = _extract_artifacts(payload)
        conn.execute(
            sa.text(
                """
                INSERT INTO calls (
                    tenant_id, provider, provider_call_id, direction,
                    campaign_id, lead_id, customer_id, initiated_by_user_id,
                    from_number_id, from_number, to_number,
                    status, outcome, provider_ended_reason,
                    started_at, ended_at, duration_seconds,
                    recording_url, transcript, summary,
                    provider_payload, created_at, updated_at
                ) VALUES (
                    :tenant_id, :provider, :provider_call_id, 'outbound',
                    :campaign_id, :lead_id, :customer_id, NULL,
                    NULL, :from_number, :to_number,
                    :status, :outcome, :ended_reason,
                    :started_at, :ended_at, :duration_seconds,
                    :recording_url, :transcript, :summary,
                    CAST(:payload AS jsonb), :created_at, :created_at
                )
                ON CONFLICT (provider, provider_call_id) DO NOTHING
                """
            ),
            {
                "tenant_id": tenant_id,
                "provider": _detect_provider(payload),
                "provider_call_id": provider_call_id,
                "campaign_id": row.campaign_id,
                "lead_id": lead_id,
                "customer_id": customer_id,
                "from_number": artifacts["from_number"],
                "to_number": artifacts["to_number"] or "",
                "status": status,
                "outcome": outcome,
                "ended_reason": artifacts["ended_reason"],
                "started_at": row.created_at,
                "ended_at": row.created_at if status == "completed" else None,
                "duration_seconds": artifacts["duration_seconds"],
                "recording_url": artifacts["recording_url"],
                "transcript": artifacts["transcript"],
                "summary": artifacts["summary"],
                "payload": json.dumps(payload) if payload else None,
                "created_at": row.created_at or datetime.now(timezone.utc),
            },
        )

    _reset_sequence(conn, "campaign_leads")
    _reset_sequence(conn, "calls")


def migrate_phone_numbers(conn: Connection) -> None:
    """Copy the number inventory, clearing every unmeasured reputation value.

    ``answer_rate`` 85.0, ``health_score`` 100 and attestation "A (Full)" were
    column defaults that no code path ever wrote. They are replaced with NULL /
    ``unknown`` so the reputation service starts from recorded evidence.
    Complaint and blocking counters are carried over: those were incremented by
    a real operator action.
    """
    if not _table_exists(conn, "legacy_twilio_phone_numbers"):
        return

    for row in _rows(conn, "SELECT * FROM legacy_twilio_phone_numbers ORDER BY id ASC"):
        provider = _clean(row.provider).lower() or "twilio"
        if provider not in {"twilio", "signalwire", "telnyx"}:
            provider = "twilio"
        parsed = normalise_phone(row.phone_number)
        status = _clean(row.status).lower()
        if status not in {"active", "retired", "released"}:
            status = "active"

        conn.execute(
            sa.text(
                """
                INSERT INTO phone_numbers (
                    id, tenant_id, provider, provider_sid, phone_number,
                    friendly_name, locality, region, country, capabilities,
                    assigned_to_user_id, assignment_type, status, is_spare,
                    health_score, health_status, answer_rate, scored_attempts,
                    spam_complaints, carrier_block_events, health_evaluated_at,
                    attestation, attestation_source, attestation_checked_at,
                    last_rotated_at, created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, :provider, NULL, :phone_number,
                    :friendly_name, :locality, :region, :country, CAST(:capabilities AS jsonb),
                    :assigned_to_user_id, :assignment_type, :status, :is_spare,
                    NULL, 'unknown', NULL, 0,
                    :spam_complaints, :carrier_block_events, NULL,
                    'unknown', NULL, NULL,
                    :last_rotated_at, :created_at, :created_at
                )
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "id": row.id,
                "tenant_id": row.tenant_id or DEFAULT_TENANT_ID,
                "provider": provider,
                "phone_number": parsed.e164 or _clean(row.phone_number)[:20],
                "friendly_name": _clean(row.friendly_name) or None,
                "locality": _clean(row.locality) or None,
                "region": _clean(row.region) or None,
                "country": parsed.country,
                "capabilities": json.dumps(row.capabilities) if row.capabilities else None,
                "assigned_to_user_id": row.assigned_to,
                "assignment_type": _clean(row.assignment_type) or None,
                "status": status,
                "is_spare": bool(row.is_spare),
                "spam_complaints": int(row.spam_complaints or 0),
                "carrier_block_events": int(row.call_blocking_events or 0),
                "last_rotated_at": row.last_rotated_at,
                "created_at": row.created_at or datetime.now(timezone.utc),
            },
        )
    _reset_sequence(conn, "phone_numbers")


def migrate_billing(conn: Connection) -> None:
    """Move wallets and the ledger onto exact decimal arithmetic.

    Float balances are cast to NUMERIC, and every historical transaction gets a
    stable idempotency reference so the new ledger's uniqueness guarantee holds
    for rows that predate it.
    """
    if not _table_exists(conn, "legacy_wallets"):
        return

    user_tenants = {row[0]: row[1] for row in _rows(conn, "SELECT id, tenant_id FROM users")}

    for row in _rows(conn, "SELECT * FROM legacy_wallets ORDER BY id ASC"):
        tenant_id = user_tenants.get(row.user_id)
        if tenant_id is None:
            continue
        balance = Decimal(str(row.balance or 0)).quantize(Decimal("0.0001"))
        if balance < 0:
            balance = Decimal("0.0000")
        currency = (_clean(row.currency) or "AUD")[:3].upper()
        conn.execute(
            sa.text(
                """
                INSERT INTO wallets (
                    id, tenant_id, user_id, balance, currency, version,
                    created_at, updated_at
                ) VALUES (
                    :id, :tenant_id, :user_id, :balance, :currency, 0,
                    COALESCE(:updated_at, now()), COALESCE(:updated_at, now())
                )
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "id": row.id,
                "tenant_id": tenant_id,
                "user_id": row.user_id,
                "balance": balance,
                "currency": currency,
                "updated_at": row.updated_at,
            },
        )
    _reset_sequence(conn, "wallets")

    if not _table_exists(conn, "legacy_transactions"):
        return

    wallet_by_user = {row[0]: row[1] for row in _rows(conn, "SELECT user_id, id FROM wallets")}
    for row in _rows(conn, "SELECT * FROM legacy_transactions ORDER BY id ASC"):
        wallet_id = wallet_by_user.get(row.user_id)
        tenant_id = user_tenants.get(row.user_id)
        if wallet_id is None or tenant_id is None:
            continue
        tx_type = _clean(row.type).lower()
        if tx_type not in {"topup", "usage", "refund", "adjustment"}:
            tx_type = "adjustment"
        status = _clean(row.status).lower()
        if status not in {"pending", "completed", "failed", "reversed"}:
            status = "completed"
        conn.execute(
            sa.text(
                """
                INSERT INTO transactions (
                    id, tenant_id, wallet_id, user_id, amount, balance_after,
                    type, status, description, reference, call_id, created_at
                ) VALUES (
                    :id, :tenant_id, :wallet_id, :user_id, :amount, NULL,
                    :type, :status, :description, :reference, NULL, :created_at
                )
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "id": row.id,
                "tenant_id": tenant_id,
                "wallet_id": wallet_id,
                "user_id": row.user_id,
                "amount": Decimal(str(row.amount or 0)).quantize(Decimal("0.0001")),
                "type": tx_type,
                "status": status,
                "description": _clean(row.description) or None,
                "reference": f"legacy:{row.id}",
                "created_at": row.created_at or datetime.now(timezone.utc),
            },
        )
    _reset_sequence(conn, "transactions")


def migrate_auth_artifacts(conn: Connection) -> None:
    """Carry over refresh tokens, reset tokens and API keys.

    Refresh tokens gain a family so that replaying a rotated token can be
    detected; each surviving token starts its own family.
    """
    user_tenants = {row[0]: row[1] for row in _rows(conn, "SELECT id, tenant_id FROM users")}

    if _table_exists(conn, "legacy_refresh_tokens"):
        for row in _rows(conn, "SELECT * FROM legacy_refresh_tokens ORDER BY id ASC"):
            if row.user_id not in user_tenants:
                continue
            conn.execute(
                sa.text(
                    """
                    INSERT INTO refresh_tokens (
                        id, user_id, token_hash, family_id, created_at,
                        expires_at, revoked_at, rotated_at
                    ) VALUES (
                        :id, :user_id, :token_hash, :family_id, :created_at,
                        :expires_at, :revoked_at, NULL
                    )
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": row.id,
                    "user_id": row.user_id,
                    "token_hash": _clean(row.token_hash)[:64],
                    "family_id": secrets.token_hex(16),
                    "created_at": row.created_at or datetime.now(timezone.utc),
                    "expires_at": row.expires_at,
                    "revoked_at": row.revoked_at,
                },
            )
        _reset_sequence(conn, "refresh_tokens")

    if _table_exists(conn, "legacy_password_reset_tokens"):
        conn.execute(
            sa.text(
                """
                INSERT INTO password_reset_tokens (
                    id, user_id, token_hash, created_at, expires_at, used_at
                )
                SELECT id, user_id, LEFT(token_hash, 64), COALESCE(created_at, now()),
                       expires_at, used_at
                FROM legacy_password_reset_tokens
                WHERE user_id IN (SELECT id FROM users)
                ON CONFLICT (id) DO NOTHING
                """
            )
        )
        _reset_sequence(conn, "password_reset_tokens")

    if _table_exists(conn, "legacy_api_keys"):
        for row in _rows(conn, "SELECT * FROM legacy_api_keys ORDER BY id ASC"):
            tenant_id = user_tenants.get(row.user_id)
            if tenant_id is None:
                continue
            conn.execute(
                sa.text(
                    """
                    INSERT INTO api_keys (
                        id, tenant_id, user_id, name, key_hash, key_prefix,
                        scopes, created_at, expires_at, last_used_at,
                        revoked_at, is_active
                    ) VALUES (
                        :id, :tenant_id, :user_id, :name, :key_hash, :key_prefix,
                        NULL, :created_at, :expires_at, :last_used_at,
                        NULL, :is_active
                    )
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": row.id,
                    "tenant_id": tenant_id,
                    "user_id": row.user_id,
                    "name": _clean(row.name) or "Migrated key",
                    "key_hash": _clean(row.key_hash)[:64],
                    "key_prefix": _clean(row.key_prefix)[:16],
                    "created_at": row.created_at or datetime.now(timezone.utc),
                    "expires_at": row.expires_at,
                    "last_used_at": row.last_used_at,
                    "is_active": bool(row.is_active),
                },
            )
        _reset_sequence(conn, "api_keys")


def migrate_telephony_operations(conn: Connection) -> None:
    """Carry over queues, transfer logs and supervisor sessions.

    Historic supervisor sessions are recorded as ``ended`` with an explicit note:
    the old code wrote a session row before attempting the carrier action and
    never reconciled the two, so none of them can be asserted to have monitored
    anything.
    """
    user_tenants = {row[0]: row[1] for row in _rows(conn, "SELECT id, tenant_id FROM users")}

    if _table_exists(conn, "legacy_queues"):
        for row in _rows(conn, "SELECT * FROM legacy_queues ORDER BY id ASC"):
            conn.execute(
                sa.text(
                    """
                    INSERT INTO queues (
                        id, tenant_id, name, provider_queue_name, priority,
                        strategy, overflow_target, max_wait_seconds,
                        created_at, updated_at
                    ) VALUES (
                        :id, :tenant_id, :name, NULL, :priority,
                        :strategy, :overflow_target, :max_wait_seconds,
                        :created_at, :created_at
                    )
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": row.id,
                    "tenant_id": row.tenant_id or DEFAULT_TENANT_ID,
                    "name": _clean(row.name),
                    "priority": row.priority or 1,
                    "strategy": _clean(row.strategy) or "round_robin",
                    "overflow_target": _clean(row.overflow_target) or None,
                    "max_wait_seconds": row.max_wait_seconds or 300,
                    "created_at": row.created_at or datetime.now(timezone.utc),
                },
            )
        _reset_sequence(conn, "queues")

    if _table_exists(conn, "legacy_call_transfer_logs"):
        for row in _rows(conn, "SELECT * FROM legacy_call_transfer_logs ORDER BY id ASC"):
            tenant_id = user_tenants.get(row.from_user_id)
            if tenant_id is None:
                continue
            transfer_type = _clean(row.transfer_type).lower()
            if transfer_type not in {"blind", "warm", "queue"}:
                transfer_type = "blind"
            status = _clean(row.status).lower()
            if status not in {"initiated", "consulting", "bridged", "cancelled", "failed"}:
                status = "initiated"
            conn.execute(
                sa.text(
                    """
                    INSERT INTO call_transfer_logs (
                        id, tenant_id, provider_call_sid, from_user_id, to_user_id,
                        to_queue_id, to_phone_e164, transfer_type, status,
                        conference_name, notes, failure_reason, created_at, completed_at
                    ) VALUES (
                        :id, :tenant_id, :sid, :from_user_id, :to_user_id,
                        :to_queue_id, NULL, :transfer_type, :status,
                        NULL, :notes, NULL, :created_at, NULL
                    )
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": row.id,
                    "tenant_id": tenant_id,
                    "sid": _clean(row.call_sid)[:128],
                    "from_user_id": row.from_user_id,
                    "to_user_id": row.to_user_id if row.to_user_id in user_tenants else None,
                    "to_queue_id": row.to_queue_id,
                    "transfer_type": transfer_type,
                    "status": status,
                    "notes": _clean(row.notes) or None,
                    "created_at": row.created_at or datetime.now(timezone.utc),
                },
            )
        _reset_sequence(conn, "call_transfer_logs")

    if _table_exists(conn, "legacy_supervisor_sessions"):
        for row in _rows(conn, "SELECT * FROM legacy_supervisor_sessions ORDER BY id ASC"):
            tenant_id = user_tenants.get(row.supervisor_id)
            if tenant_id is None:
                continue
            mode = _clean(row.mode).lower()
            if mode not in {"listen", "whisper", "barge", "takeover"}:
                mode = "listen"
            conn.execute(
                sa.text(
                    """
                    INSERT INTO supervisor_sessions (
                        id, tenant_id, supervisor_user_id, agent_user_id,
                        provider_call_sid, conference_name, supervisor_call_sid,
                        mode, status, failure_reason, started_at, ended_at
                    ) VALUES (
                        :id, :tenant_id, :supervisor_user_id, :agent_user_id,
                        :sid, NULL, NULL,
                        :mode, 'ended', :failure_reason, :started_at, :started_at
                    )
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": row.id,
                    "tenant_id": tenant_id,
                    "supervisor_user_id": row.supervisor_id,
                    "agent_user_id": row.agent_id if row.agent_id in user_tenants else None,
                    "sid": _clean(row.call_sid)[:128],
                    "mode": mode,
                    "failure_reason": (
                        "Recorded before carrier confirmation existed; "
                        "monitoring cannot be asserted for this session."
                    ),
                    "started_at": row.created_at or datetime.now(timezone.utc),
                },
            )
        _reset_sequence(conn, "supervisor_sessions")


def migrate_audit_logs(conn: Connection) -> None:
    if not _table_exists(conn, "legacy_audit_logs"):
        return
    conn.execute(
        sa.text(
            """
            INSERT INTO audit_logs (
                id, tenant_id, actor_user_id, action, entity_type, entity_id,
                detail, ip_address, created_at
            )
            SELECT
                l.id,
                COALESCE(l.tenant_id, :default_tenant),
                CASE WHEN u.id IS NULL THEN NULL ELSE l.user_id END,
                LEFT(l.action, 128),
                NULL,
                NULL,
                CAST(l.details AS jsonb),
                NULL,
                COALESCE(l.created_at, now())
            FROM legacy_audit_logs l
            LEFT JOIN users u ON u.id = l.user_id
            ON CONFLICT (id) DO NOTHING
            """
        ),
        {"default_tenant": DEFAULT_TENANT_ID},
    )
    _reset_sequence(conn, "audit_logs")


# ------------------------------------------------------- provider payload maps
def _detect_provider(payload: dict) -> str:
    provider = _clean(payload.get("provider")).lower()
    if provider in {"vapi", "signalwire", "twilio", "telnyx"}:
        return provider
    # Vapi call objects carry an assistantId / phoneNumberId pair.
    if payload.get("assistantId") or payload.get("phoneNumberId"):
        return "vapi"
    return "vapi"


def _derive_outcome(payload: dict, legacy_status: str) -> tuple[str, str]:
    """Map a stored provider snapshot onto (outcome, call status).

    Delegates to the platform's single classifier so historical rows carry
    exactly the same vocabulary as calls recorded from now on.
    """
    nested = payload.get("call") if isinstance(payload.get("call"), dict) else {}
    reason = _clean(payload.get("endedReason") or nested.get("endedReason"))
    status = _clean(payload.get("status") or nested.get("status")) or legacy_status
    artifacts = _extract_artifacts(payload)
    result = classify(
        reason,
        status=status,
        duration_seconds=artifacts["duration_seconds"],
    )
    return (result.outcome.value, result.status.value)


def _extract_artifacts(payload: dict) -> dict[str, Any]:
    artifact = payload.get("artifact") if isinstance(payload.get("artifact"), dict) else {}
    analysis = payload.get("analysis") if isinstance(payload.get("analysis"), dict) else {}
    customer = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
    recording = artifact.get("recording") if isinstance(artifact.get("recording"), dict) else {}

    duration = payload.get("durationSeconds") or payload.get("duration")
    try:
        duration_seconds = int(float(duration)) if duration is not None else None
    except (TypeError, ValueError):
        duration_seconds = None

    return {
        "transcript": _clean(payload.get("transcript") or artifact.get("transcript")) or None,
        "summary": _clean(analysis.get("summary") or payload.get("summary")) or None,
        "recording_url": _clean(
            payload.get("recordingUrl")
            or artifact.get("recordingUrl")
            or artifact.get("stereoRecordingUrl")
            or recording.get("url")
        )
        or None,
        "ended_reason": _clean(payload.get("endedReason"))[:128] or None,
        "from_number": _clean(
            (payload.get("phoneNumber") or {}).get("number")
            if isinstance(payload.get("phoneNumber"), dict)
            else payload.get("from")
        )[:20]
        or None,
        "to_number": _clean(customer.get("number") or payload.get("to"))[:20] or None,
        "duration_seconds": duration_seconds,
    }


# ------------------------------------------------------------------ entrypoint
def run(conn: Connection) -> None:
    migrate_tenants(conn)
    migrate_users(conn)
    migrate_tenant_settings(conn)
    customer_map = migrate_customers(conn)
    migrate_campaigns(conn)
    migrate_phone_numbers(conn)
    migrate_leads_and_calls(conn, customer_map)
    migrate_billing(conn)
    migrate_auth_artifacts(conn)
    migrate_telephony_operations(conn)
    migrate_audit_logs(conn)

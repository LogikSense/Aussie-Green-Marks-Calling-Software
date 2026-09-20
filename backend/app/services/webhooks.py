"""Delivering events to an organisation's endpoint.

Every attempt goes through :func:`app.core.http.fetch` — the same allowlist,
resolved-address and redirect checks as any other tenant-chosen URL — because
a webhook URL is exactly the kind of tenant-supplied destination that guard
exists for.

Each request is signed the way the industry has settled on: an HMAC-SHA256 of
``"<timestamp>.<body>"`` with the organisation's secret, sent as
``X-Webhook-Signature: t=<timestamp>,v1=<hex>``. The receiver recomputes it
over the exact bytes it received, and the timestamp lets it refuse a replay.
The bytes are sent verbatim (not re-serialised), so what was signed is what
arrived.

A 2xx is delivery. Anything else is retried on an exponential backoff with
jitter, up to a maximum, after which the delivery is marked failed with the
last reason and left for an operator to redeliver. Two failures are not
retried at all, because retrying cannot fix them: a ``410 Gone`` from the
receiver, and a refusal by our own egress guard.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.http import EgressBlockedError, fetch
from app.core.security import decrypt_secret
from app.models.enums import WebhookDeliveryStatus
from app.models.tenancy import TenantSettings, WebhookDelivery

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-Webhook-Signature"
USER_AGENT = "outcalling-webhooks/1"


@dataclass(frozen=True)
class DeliveryPassResult:
    attempted: int = 0
    delivered: int = 0
    retried: int = 0
    failed: int = 0


def canonical_body(payload: dict) -> bytes:
    """The bytes that are signed and sent. Stable key order, no whitespace."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def sign(secret: str, *, timestamp: int, body: bytes) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify_signature(secret: str, *, header: str, body: bytes, tolerance_seconds: int = 300) -> bool:
    """What a receiver does. Kept here so the tests prove both halves agree."""
    parts = dict(item.split("=", 1) for item in header.split(",") if "=" in item)
    try:
        timestamp = int(parts.get("t", ""))
    except ValueError:
        return False
    if abs(int(datetime.now(timezone.utc).timestamp()) - timestamp) > tolerance_seconds:
        return False
    expected = sign(secret, timestamp=timestamp, body=body).split("v1=", 1)[1]
    return hmac.compare_digest(expected, parts.get("v1", ""))


def backoff_delay(attempt: int) -> timedelta:
    """Seconds to wait before attempt ``attempt`` (1-based), with jitter.

    Doubling from the base up to the ceiling, then ±20% so a burst of failures
    against one endpoint does not come back as a burst.
    """
    base = settings.webhook_backoff_base_seconds * (2 ** max(0, attempt - 1))
    capped = min(base, settings.webhook_backoff_max_seconds)
    return timedelta(seconds=capped * random.uniform(0.8, 1.2))


async def deliver(db: Session, delivery: WebhookDelivery) -> bool:
    """One attempt. Returns True when the receiver accepted it."""
    now = datetime.now(timezone.utc)
    delivery.attempts += 1
    delivery.last_attempt_at = now

    secret_row = db.execute(
        select(TenantSettings.webhook_secret).where(TenantSettings.tenant_id == delivery.tenant_id)
    ).scalar_one_or_none()
    secret = decrypt_secret(secret_row) if secret_row else ""

    body = canonical_body(delivery.payload)
    timestamp = int(now.timestamp())
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "X-Webhook-Id": delivery.event_id,
        "X-Webhook-Event": delivery.event.value,
        "X-Webhook-Timestamp": str(timestamp),
        "X-Webhook-Attempt": str(delivery.attempts),
    }
    if secret:
        headers[SIGNATURE_HEADER] = sign(secret, timestamp=timestamp, body=body)

    try:
        result = await fetch(
            delivery.url,
            method="POST",
            headers=headers,
            content=body,
            timeout=settings.webhook_timeout_seconds,
        )
    except EgressBlockedError as exc:
        # Our own guard refused: an allowlist or address problem an operator
        # must fix. Retrying cannot change the answer.
        _fail(delivery, reason=exc.message, status_code=None, final=True)
        return False
    except httpx.HTTPError as exc:
        _fail(delivery, reason=f"Could not reach the endpoint: {exc}", status_code=None)
        return False

    delivery.last_status_code = result.status_code
    if 200 <= result.status_code < 300:
        delivery.status = WebhookDeliveryStatus.DELIVERED
        delivery.delivered_at = now
        delivery.next_attempt_at = None
        delivery.last_error = None
        return True

    reason = f"The endpoint answered {result.status_code}."
    _fail(delivery, reason=reason, status_code=result.status_code, final=result.status_code == 410)
    return False


def _fail(delivery: WebhookDelivery, *, reason: str, status_code: int | None, final: bool = False) -> None:
    delivery.last_status_code = status_code
    delivery.last_error = reason[:500]
    if final or delivery.attempts >= settings.webhook_max_attempts:
        delivery.status = WebhookDeliveryStatus.FAILED
        delivery.next_attempt_at = None
        logger.warning(
            "webhook_failed tenant_id=%s event=%s attempts=%s reason=%s",
            delivery.tenant_id, delivery.event.value, delivery.attempts, reason,
        )
        return
    delivery.next_attempt_at = datetime.now(timezone.utc) + backoff_delay(delivery.attempts)


def due(db: Session, *, limit: int) -> list[WebhookDelivery]:
    """Pending deliveries whose time has come, oldest first.

    On PostgreSQL the rows are claimed with ``SKIP LOCKED`` so several worker
    processes never fight over one delivery; SQLite has no row locks and runs
    a single worker anyway.
    """
    query = (
        select(WebhookDelivery)
        .where(
            WebhookDelivery.status == WebhookDeliveryStatus.PENDING,
            WebhookDelivery.next_attempt_at <= datetime.now(timezone.utc),
        )
        .order_by(WebhookDelivery.next_attempt_at, WebhookDelivery.id)
        .limit(limit)
    )
    if db.get_bind().dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    return list(db.execute(query).scalars().all())


async def run_delivery_pass(db: Session, *, limit: int = 50) -> DeliveryPassResult:
    """Attempt every due delivery once. Each outcome is committed on its own,
    so one slow endpoint cannot hold the others' rows."""
    rows = due(db, limit=limit)
    delivered = retried = failed = 0
    for delivery in rows:
        ok = await deliver(db, delivery)
        if ok:
            delivered += 1
        elif delivery.status is WebhookDeliveryStatus.FAILED:
            failed += 1
        else:
            retried += 1
        db.commit()
    return DeliveryPassResult(attempted=len(rows), delivered=delivered, retried=retried, failed=failed)


def redeliver(delivery: WebhookDelivery) -> None:
    """Put a failed (or delivered) event back on the queue, from attempt one."""
    delivery.status = WebhookDeliveryStatus.PENDING
    delivery.attempts = 0
    delivery.next_attempt_at = datetime.now(timezone.utc)
    delivery.last_error = None

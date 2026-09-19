"""Telling an organisation what happened, as it happens.

An event is a fact that has already occurred. Raising one here does two
things and nothing else: it writes a durable delivery row inside the caller's
transaction — so the event cannot be lost between "it happened" and "we told
them" — and it nudges the worker. The HTTP part lives in
:mod:`app.services.webhooks`; nothing in the request path waits on a tenant's
endpoint, because a slow endpoint must never slow a call.

Payloads are the same shapes the API returns (``CallOut``, ``CampaignOut``…),
serialised the same way, so a receiver reads one vocabulary whether it polls
or listens. The envelope carries a stable ``id`` the receiver can deduplicate
on, because retries resend the same event.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.enums import WebhookDeliveryStatus, WebhookEvent
from app.models.tenancy import TenantSettings, WebhookDelivery

logger = logging.getLogger(__name__)

#: Payload schema version. Bumped only for a change a receiver must act on.
PAYLOAD_VERSION = 1

#: What each event means, in the receiver's terms. The single place the picker,
#: the docs and the test message read from.
EVENT_DESCRIPTIONS: dict[WebhookEvent, str] = {
    WebhookEvent.CALL_COMPLETED: "A call ended and its outcome is known.",
    WebhookEvent.CALL_HANDED_OFF: "A call was handed to a person, by the agent or a colleague.",
    WebhookEvent.CAMPAIGN_STARTED: "A campaign began dialling.",
    WebhookEvent.CAMPAIGN_PAUSED: "A campaign was paused.",
    WebhookEvent.CAMPAIGN_COMPLETED: "A campaign has no leads left to dial.",
    WebhookEvent.CONTACT_CREATED: "A contact was added, by hand or by an inbound call.",
    WebhookEvent.CONTACTS_IMPORTED: "A contact list was imported.",
    WebhookEvent.NUMBER_ROTATED: "A caller ID was retired and replaced.",
    WebhookEvent.WALLET_LOW: "The organisation's balance fell to its low-balance threshold.",
    WebhookEvent.WEBHOOK_TEST: "A test sent from Settings to prove the endpoint.",
}


def subscription(db: Session, tenant_id: int) -> tuple[Optional[str], set[WebhookEvent]]:
    """The organisation's endpoint and the events it wants. None means none."""
    row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None or not (row.webhook_url or "").strip():
        return None, set()
    if row.webhook_events is None:
        return row.webhook_url.strip(), set(WebhookEvent)
    wanted: set[WebhookEvent] = set()
    for item in row.webhook_events:
        try:
            wanted.add(WebhookEvent(str(item)))
        except ValueError:
            # A name from a removed event; ignored rather than fatal.
            continue
    return row.webhook_url.strip(), wanted


def emit(
    db: Session,
    *,
    tenant_id: int,
    event: WebhookEvent,
    data: Mapping[str, Any],
    force: bool = False,
) -> Optional[WebhookDelivery]:
    """Record that ``event`` happened, for delivery.

    Returns the delivery row, or None when the organisation has no endpoint or
    did not ask for this event. ``force`` bypasses the selection — used for the
    test event, which an operator has explicitly asked for.
    """
    url, wanted = subscription(db, tenant_id)
    if url is None or (event not in wanted and not force):
        return None

    now = datetime.now(timezone.utc)
    delivery = WebhookDelivery(
        tenant_id=tenant_id,
        event_id=str(uuid.uuid4()),
        event=event,
        url=url,
        payload={
            "version": PAYLOAD_VERSION,
            "event": event.value,
            "occurred_at": now.isoformat(),
            "data": dict(data),
        },
        status=WebhookDeliveryStatus.PENDING,
        attempts=0,
        next_attempt_at=now,
    )
    delivery.payload["id"] = delivery.event_id
    db.add(delivery)
    db.flush()

    # Wake the worker in this process; another process picks it up on its next
    # tick regardless. Imported here to keep the worker optional for callers.
    from app.workers.dialer import request_pass

    request_pass()
    return delivery


def as_json(model: Any) -> dict:
    """A response schema as event data, serialised exactly as the API would."""
    return model.model_dump(mode="json", by_alias=True)

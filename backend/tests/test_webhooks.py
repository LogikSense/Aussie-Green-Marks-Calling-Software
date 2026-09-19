"""Outbound webhooks.

``webhook_url`` and ``webhook_secret`` existed and nothing ever used them.
What is worth holding now: an event is written durably in the transaction
that produced it; delivery is signed over the exact bytes sent, retried on a
backoff, and gives up only when retrying cannot help; the operator can see
every attempt and send again; and every place a fact happens raises it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.http import EgressBlockedError, FetchResult
from app.core.security import encrypt_secret
from app.models import (
    Call,
    CallDirection,
    CallStatus,
    Campaign,
    CampaignStatus,
    Customer,
    Provider,
    Role,
    TenantSettings,
    WebhookDelivery,
    WebhookDeliveryStatus,
    WebhookEvent,
)
from app.services import billing, calls as call_service, events, webhooks
from app.providers.base import CallSnapshot

SECRET = "whsec_test_secret"


@pytest.fixture
def subscribed(db, tenant_factory, user_factory, monkeypatch):
    """An organisation with an endpoint, a secret, and every event wanted."""
    tenant = tenant_factory()
    owner = user_factory(tenant, Role.ADMIN)
    db.add(
        TenantSettings(
            tenant_id=tenant.id,
            webhook_url="https://crm.example.com/hooks",
            webhook_secret=encrypt_secret(SECRET),
            webhook_events=None,
        )
    )
    db.flush()
    # The worker is not running under test; emit must not fail for want of it.
    monkeypatch.setattr("app.workers.dialer.request_pass", lambda: False)
    return {"tenant": tenant, "owner": owner}


class Endpoint:
    """Stands in for the tenant's server. Records what it received."""

    def __init__(self, *, status_code=200, raises=None):
        self.status_code = status_code
        self.raises = raises
        self.received: list[dict] = []

    async def __call__(self, url, *, method, headers, content, timeout):
        if self.raises:
            raise self.raises
        self.received.append({"url": url, "method": method, "headers": headers, "body": content})
        return FetchResult(status_code=self.status_code, headers={}, text="", url=url)


@pytest.fixture
def endpoint(monkeypatch):
    def _install(**kwargs):
        stub = Endpoint(**kwargs)
        monkeypatch.setattr(webhooks, "fetch", stub)
        return stub
    return _install


# ================================================================ emitting
def test_an_event_is_written_durably_with_a_stable_id(db, subscribed):
    delivery = events.emit(
        db, tenant_id=subscribed["tenant"].id, event=WebhookEvent.CONTACT_CREATED, data={"id": 1}
    )
    assert delivery is not None
    assert delivery.status is WebhookDeliveryStatus.PENDING
    assert delivery.payload["id"] == delivery.event_id
    assert delivery.payload["event"] == "contact.created"
    assert delivery.payload["data"] == {"id": 1}
    assert delivery.url == "https://crm.example.com/hooks"


def test_nothing_is_written_without_an_endpoint(db, tenant_factory, monkeypatch):
    monkeypatch.setattr("app.workers.dialer.request_pass", lambda: False)
    tenant = tenant_factory()
    assert events.emit(db, tenant_id=tenant.id, event=WebhookEvent.CONTACT_CREATED, data={}) is None


def test_only_chosen_events_are_written(db, subscribed):
    row = db.execute(select(TenantSettings)).scalar_one()
    row.webhook_events = ["call.completed"]
    db.flush()
    tenant_id = subscribed["tenant"].id

    assert events.emit(db, tenant_id=tenant_id, event=WebhookEvent.CONTACT_CREATED, data={}) is None
    assert events.emit(db, tenant_id=tenant_id, event=WebhookEvent.CALL_COMPLETED, data={}) is not None
    # The test event is the one an operator asked for by hand.
    assert events.emit(
        db, tenant_id=tenant_id, event=WebhookEvent.WEBHOOK_TEST, data={}, force=True
    ) is not None


# =============================================================== delivering
@pytest.mark.asyncio
async def test_a_delivery_is_signed_over_the_exact_bytes_sent(db, subscribed, endpoint):
    server = endpoint(status_code=200)
    delivery = events.emit(
        db, tenant_id=subscribed["tenant"].id, event=WebhookEvent.CALL_COMPLETED, data={"z": 1, "a": "é"}
    )

    assert await webhooks.deliver(db, delivery) is True

    (request,) = server.received
    assert request["method"] == "POST"
    assert request["headers"]["X-Webhook-Event"] == "call.completed"
    assert request["headers"]["X-Webhook-Id"] == delivery.event_id
    # What the receiver does — over the bytes it got, not a re-serialisation.
    assert webhooks.verify_signature(
        SECRET, header=request["headers"]["X-Webhook-Signature"], body=request["body"]
    )
    assert not webhooks.verify_signature(SECRET, header=request["headers"]["X-Webhook-Signature"], body=request["body"] + b" ")
    assert delivery.status is WebhookDeliveryStatus.DELIVERED
    assert delivery.last_status_code == 200


@pytest.mark.asyncio
async def test_a_failure_is_retried_later_with_the_reason_kept(db, subscribed, endpoint, monkeypatch):
    endpoint(status_code=503)
    delivery = events.emit(db, tenant_id=subscribed["tenant"].id, event=WebhookEvent.CALL_COMPLETED, data={})

    assert await webhooks.deliver(db, delivery) is False

    assert delivery.status is WebhookDeliveryStatus.PENDING
    assert delivery.attempts == 1
    assert delivery.last_status_code == 503
    assert "503" in delivery.last_error
    assert delivery.next_attempt_at > datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_backoff_grows_and_is_capped():
    first = webhooks.backoff_delay(1).total_seconds()
    fifth = webhooks.backoff_delay(5).total_seconds()
    huge = webhooks.backoff_delay(40).total_seconds()
    assert first < fifth
    assert huge <= settings.webhook_backoff_max_seconds * 1.2


@pytest.mark.asyncio
async def test_after_the_maximum_attempts_it_is_marked_failed(db, subscribed, endpoint, monkeypatch):
    monkeypatch.setattr(settings, "webhook_max_attempts", 3)
    endpoint(status_code=500)
    delivery = events.emit(db, tenant_id=subscribed["tenant"].id, event=WebhookEvent.CALL_COMPLETED, data={})

    for _ in range(3):
        await webhooks.deliver(db, delivery)

    assert delivery.status is WebhookDeliveryStatus.FAILED
    assert delivery.attempts == 3
    assert delivery.next_attempt_at is None


@pytest.mark.asyncio
async def test_gone_is_not_retried(db, subscribed, endpoint):
    """410 means the receiver has said this URL is finished. Retrying is noise."""
    endpoint(status_code=410)
    delivery = events.emit(db, tenant_id=subscribed["tenant"].id, event=WebhookEvent.CALL_COMPLETED, data={})
    await webhooks.deliver(db, delivery)
    assert delivery.status is WebhookDeliveryStatus.FAILED
    assert delivery.attempts == 1


@pytest.mark.asyncio
async def test_our_own_egress_guard_fails_fast_with_the_way_out(db, subscribed, endpoint):
    """An allowlist problem is an operator's to fix; no retry can change it."""
    endpoint(raises=EgressBlockedError("crm.example.com is not on the outbound allowlist."))
    delivery = events.emit(db, tenant_id=subscribed["tenant"].id, event=WebhookEvent.CALL_COMPLETED, data={})
    await webhooks.deliver(db, delivery)
    assert delivery.status is WebhookDeliveryStatus.FAILED
    assert "allowlist" in delivery.last_error


@pytest.mark.asyncio
async def test_an_unreachable_endpoint_is_retried(db, subscribed, endpoint):
    endpoint(raises=httpx.ConnectError("refused"))
    delivery = events.emit(db, tenant_id=subscribed["tenant"].id, event=WebhookEvent.CALL_COMPLETED, data={})
    await webhooks.deliver(db, delivery)
    assert delivery.status is WebhookDeliveryStatus.PENDING
    assert "Could not reach" in delivery.last_error


@pytest.mark.asyncio
async def test_the_pass_sends_only_what_is_due(db, subscribed, endpoint, monkeypatch):
    server = endpoint(status_code=200)
    monkeypatch.setattr(db, "commit", lambda: None)
    tenant_id = subscribed["tenant"].id
    ready = events.emit(db, tenant_id=tenant_id, event=WebhookEvent.CALL_COMPLETED, data={"n": 1})
    later = events.emit(db, tenant_id=tenant_id, event=WebhookEvent.CALL_COMPLETED, data={"n": 2})
    later.next_attempt_at = datetime.now(timezone.utc) + timedelta(hours=1)
    db.flush()

    outcome = await webhooks.run_delivery_pass(db)

    assert outcome.attempted == 1 and outcome.delivered == 1
    assert ready.status is WebhookDeliveryStatus.DELIVERED
    assert later.status is WebhookDeliveryStatus.PENDING
    assert len(server.received) == 1


def test_redeliver_starts_again_from_attempt_one(db, subscribed):
    delivery = events.emit(db, tenant_id=subscribed["tenant"].id, event=WebhookEvent.CALL_COMPLETED, data={})
    delivery.status = WebhookDeliveryStatus.FAILED
    delivery.attempts = 8
    delivery.last_error = "gave up"
    webhooks.redeliver(delivery)
    assert delivery.status is WebhookDeliveryStatus.PENDING
    assert delivery.attempts == 0
    assert delivery.last_error is None


# ============================================================ the sources
def _pending(db, event):
    return db.execute(
        select(WebhookDelivery).where(WebhookDelivery.event == event)
    ).scalars().all()


def test_a_finished_call_raises_call_completed_with_the_api_shape(db, subscribed):
    tenant, owner = subscribed["tenant"], subscribed["owner"]
    billing.get_or_create_wallet(db, tenant_id=tenant.id, user_id=owner.id)
    call = Call(
        tenant_id=tenant.id, provider=Provider.SIGNALWIRE, provider_call_id="wh-1",
        direction=CallDirection.OUTBOUND, to_number="+61406511984", status=CallStatus.IN_PROGRESS,
        started_at=datetime.now(timezone.utc),
    )
    db.add(call)
    db.flush()

    call_service.apply_snapshot(
        db, call=call,
        snapshot=CallSnapshot(
            provider_call_id="wh-1", status=CallStatus.COMPLETED, ended_reason="customer-ended-call",
            duration_seconds=42, ended_at=datetime.now(timezone.utc), summary="Booked an audit.",
        ),
    )

    (delivery,) = _pending(db, WebhookEvent.CALL_COMPLETED)
    data = delivery.payload["data"]
    assert data["id"] == call.id
    assert data["outcome"] == "answered_human"
    assert data["outcome_label"]
    assert data["summary"] == "Booked an audit."
    assert "transcript" not in data


def test_a_redelivered_provider_webhook_raises_the_event_once(db, subscribed):
    """finalise runs once per call; so must the event."""
    tenant, owner = subscribed["tenant"], subscribed["owner"]
    billing.get_or_create_wallet(db, tenant_id=tenant.id, user_id=owner.id)
    call = Call(
        tenant_id=tenant.id, provider=Provider.SIGNALWIRE, provider_call_id="wh-2",
        direction=CallDirection.OUTBOUND, to_number="+61406511984", status=CallStatus.IN_PROGRESS,
    )
    db.add(call)
    db.flush()
    snapshot = CallSnapshot(provider_call_id="wh-2", status=CallStatus.COMPLETED, ended_reason="customer-ended-call", duration_seconds=5, ended_at=datetime.now(timezone.utc))
    call_service.apply_snapshot(db, call=call, snapshot=snapshot)
    call_service.apply_snapshot(db, call=call, snapshot=snapshot)
    assert len(_pending(db, WebhookEvent.CALL_COMPLETED)) == 1


def test_a_campaign_that_runs_out_of_leads_raises_campaign_completed(db, subscribed):
    from app.services import dialer

    campaign = Campaign(
        tenant_id=subscribed["tenant"].id, name="Done", provider=Provider.SIGNALWIRE,
        status=CampaignStatus.RUNNING, agent_prompt="x", created_by_user_id=subscribed["owner"].id,
    )
    db.add(campaign)
    db.flush()

    dialer._complete_finished_campaigns(db)

    (delivery,) = _pending(db, WebhookEvent.CAMPAIGN_COMPLETED)
    assert delivery.payload["data"]["id"] == campaign.id
    assert delivery.payload["data"]["status"] == "completed"


def test_the_balance_crossing_the_threshold_raises_wallet_low_once(db, subscribed):
    tenant, owner = subscribed["tenant"], subscribed["owner"]
    row = db.execute(select(TenantSettings)).scalar_one()
    row.low_balance_threshold = Decimal("10")
    wallet = billing.get_or_create_wallet(db, tenant_id=tenant.id, user_id=owner.id)
    wallet.balance = Decimal("12")
    db.flush()

    billing._apply_delta(db, wallet.id, Decimal("-3"))   # 12 -> 9: crosses
    billing._apply_delta(db, wallet.id, Decimal("-3"))   # 9 -> 6: already below
    billing._apply_delta(db, wallet.id, Decimal("+20"))  # top up: re-arms
    billing._apply_delta(db, wallet.id, Decimal("-20"))  # 26 -> 6: crosses again

    deliveries = _pending(db, WebhookEvent.WALLET_LOW)
    assert len(deliveries) == 2
    assert deliveries[0].payload["data"]["balance"] == "9.0000"
    assert deliveries[0].payload["data"]["threshold"] == "10.0000"


def test_no_threshold_means_no_alert(db, subscribed):
    tenant, owner = subscribed["tenant"], subscribed["owner"]
    wallet = billing.get_or_create_wallet(db, tenant_id=tenant.id, user_id=owner.id)
    wallet.balance = Decimal("5")
    db.flush()
    billing._apply_delta(db, wallet.id, Decimal("-4"))
    assert _pending(db, WebhookEvent.WALLET_LOW) == []

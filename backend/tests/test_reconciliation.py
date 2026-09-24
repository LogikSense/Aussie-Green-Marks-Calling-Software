"""Call reconciliation.

The property that matters: a call resolves whether or not its webhook ever
arrives. Without this, a deployment with no public callback address — local
development, anything behind a firewall, or simply a provider that dropped the
event — leaves leads stuck in ``dialing`` for ever, credit held against calls
that finished, and caller-ID reputation missing the outcomes it is scored on.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core.errors import ProviderError
from app.models import (
    Call,
    CallOutcome,
    CallStatus,
    Campaign,
    CampaignLead,
    CampaignStatus,
    Customer,
    LeadStatus,
    PhoneNumber,
    Provider,
    Role,
    Transaction,
    TransactionStatus,
)
from app.providers.base import CallSnapshot
from app.services import billing, calls as call_service, reconciliation


class StubProvider:
    """Answers `fetch_call` with a scripted snapshot, or refuses."""

    name = Provider.SIGNALWIRE
    uses_owned_caller_id = True

    def __init__(self, snapshot=None, error=None):
        self.snapshot = snapshot
        self.error = error
        self.fetches = 0

    async def fetch_call(self, provider_call_id):
        self.fetches += 1
        if self.error:
            raise self.error
        return self.snapshot

    async def place_call(self, request):  # pragma: no cover - unused
        raise NotImplementedError

    async def cancel_call(self, provider_call_id):  # pragma: no cover
        return True

    def parse_webhook(self, payload):  # pragma: no cover
        return None


@pytest.fixture
def world(db, tenant_factory, user_factory):
    tenant = tenant_factory()
    owner = user_factory(tenant, Role.ADMIN)

    wallet = billing.get_or_create_wallet(db, tenant_id=tenant.id, user_id=owner.id)
    wallet.balance = Decimal("20.0000")

    number = PhoneNumber(
        tenant_id=tenant.id,
        provider=Provider.SIGNALWIRE,
        phone_number="+61345178340",
        country="AU",
    )
    campaign = Campaign(
        tenant_id=tenant.id,
        name="Reconcile test",
        provider=Provider.SIGNALWIRE,
        status=CampaignStatus.RUNNING,
        created_by_user_id=owner.id,
        agent_prompt="Hello.",
        max_attempts=3,
    )
    customer = Customer(
        tenant_id=tenant.id,
        external_id="C-1",
        first_name="Marcus",
        last_name="Vance",
        phone_raw="+61406511984",
        phone_e164="+61406511984",
    )
    db.add_all([number, campaign, customer])
    db.flush()

    lead = CampaignLead(
        tenant_id=tenant.id,
        campaign_id=campaign.id,
        customer_id=customer.id,
        status=LeadStatus.DIALING,
        attempt_count=1,
    )
    db.add(lead)
    db.flush()

    call = call_service.create_call(
        db,
        tenant_id=tenant.id,
        provider=Provider.SIGNALWIRE,
        to_number=customer.phone_e164,
        from_number=number,
        customer=customer,
        campaign=campaign,
        lead=lead,
        initiated_by_user_id=owner.id,
    )
    call.provider_call_id = "stub-1"
    call.status = CallStatus.IN_PROGRESS
    call.started_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    billing.authorise_call(db, call=call, user_id=owner.id)
    db.flush()

    return {
        "tenant": tenant,
        "owner": owner,
        "wallet": wallet,
        "number": number,
        "campaign": campaign,
        "lead": lead,
        "call": call,
    }


def _go_quiet(db, call, seconds=None):
    """Age the call past the quiet threshold."""
    call.updated_at = datetime.now(timezone.utc) - timedelta(
        seconds=seconds or reconciliation.QUIET_AFTER_SECONDS + 10
    )
    db.flush()


def _use(monkeypatch, provider):
    monkeypatch.setattr(
        "app.services.calls.get_voice_provider", lambda db, tenant_id, prov: provider
    )


# ================================================== finding what needs chasing
def test_a_fresh_call_is_left_alone(db, world):
    """A call that has just reported is not polled; the webhook wins the race."""
    assert reconciliation.find_quiet_calls(db) == []


def test_a_quiet_call_is_picked_up(db, world):
    _go_quiet(db, world["call"])
    assert [c.id for c in reconciliation.find_quiet_calls(db)] == [world["call"].id]


def test_a_finished_call_is_never_polled(db, world):
    call = world["call"]
    call.status = CallStatus.COMPLETED
    _go_quiet(db, call)
    assert reconciliation.find_quiet_calls(db) == []


# ============================================ resolving without a webhook
@pytest.mark.asyncio
async def test_a_call_resolves_by_polling_when_no_webhook_arrives(db, world, monkeypatch):
    """The headline behaviour: results arrive without a public callback URL."""
    call, wallet, lead = world["call"], world["wallet"], world["lead"]
    _go_quiet(db, call)

    _use(
        monkeypatch,
        StubProvider(
            CallSnapshot(
                provider_call_id="stub-1",
                status=CallStatus.COMPLETED,
                ended_reason="customer-ended-call",
                duration_seconds=90,
                ended_at=datetime.now(timezone.utc),
                transcript="Assistant: Hello.\nCaller: Hi.",
            )
        ),
    )

    result = await reconciliation.run_once(db)

    assert result.resolved == 1
    assert call.status is CallStatus.COMPLETED
    assert call.outcome is CallOutcome.ANSWERED_HUMAN
    assert call.transcript

    # And everything a webhook would have triggered has happened exactly once.
    db.refresh(lead)
    assert lead.status is LeadStatus.COMPLETED
    db.refresh(wallet)
    assert wallet.balance == Decimal("19.0000")  # two minutes, rounded up
    assert db.query(Transaction).count() == 1


@pytest.mark.asyncio
async def test_polling_and_a_webhook_together_bill_once(db, world, monkeypatch):
    """Both paths go through apply_snapshot, so a race cannot double-charge."""
    call, wallet = world["call"], world["wallet"]
    snapshot = CallSnapshot(
        provider_call_id="stub-1",
        status=CallStatus.COMPLETED,
        ended_reason="customer-ended-call",
        duration_seconds=45,
        ended_at=datetime.now(timezone.utc),
    )

    # The webhook lands first.
    call_service.apply_snapshot(db, call=call, snapshot=snapshot)
    db.flush()
    balance_after_webhook = wallet.balance

    # Then the poller asks anyway.
    _go_quiet(db, call)
    _use(monkeypatch, StubProvider(snapshot))
    await reconciliation.run_once(db)

    db.refresh(wallet)
    assert wallet.balance == balance_after_webhook
    assert db.query(Transaction).count() == 1


@pytest.mark.asyncio
async def test_a_call_still_in_progress_is_left_running(db, world, monkeypatch):
    call = world["call"]
    _go_quiet(db, call)
    _use(
        monkeypatch,
        StubProvider(
            CallSnapshot(provider_call_id="stub-1", status=CallStatus.IN_PROGRESS)
        ),
    )

    result = await reconciliation.run_once(db)

    assert result.resolved == 0
    assert call.status is CallStatus.IN_PROGRESS
    # The quiet timer is reset, so the next poll is an interval away.
    assert reconciliation.find_quiet_calls(db) == []


# ================================================== when the provider is down
@pytest.mark.asyncio
async def test_an_unreachable_provider_leaves_the_call_for_next_time(
    db, world, monkeypatch
):
    """A provider outage is not the call's fault and must not close it."""
    call = world["call"]
    _go_quiet(db, call)
    _use(
        monkeypatch,
        StubProvider(error=ProviderError("upstream down", provider="SignalWire")),
    )

    result = await reconciliation.run_once(db)

    assert result.unavailable == 1
    assert result.resolved == 0
    assert call.status is CallStatus.IN_PROGRESS
    assert call.outcome is None


# ========================================================= giving up sensibly
@pytest.mark.asyncio
async def test_a_call_the_provider_never_accepted_is_abandoned_and_refunded(
    db, world, monkeypatch
):
    call, wallet = world["call"], world["wallet"]
    call.provider_call_id = None
    call.status = CallStatus.QUEUED
    call.started_at = None
    call.queued_at = datetime.now(timezone.utc) - timedelta(
        minutes=reconciliation.NEVER_PLACED_AFTER_MINUTES + 1
    )
    _go_quiet(db, call)

    result = await reconciliation.run_once(db)

    assert result.abandoned == 1
    assert call.outcome is CallOutcome.PROVIDER_ERROR
    # A call that never happened is not charged for.
    db.refresh(wallet)
    assert wallet.balance == Decimal("20.0000")
    transaction = db.query(Transaction).one()
    assert transaction.status is TransactionStatus.REVERSED


@pytest.mark.asyncio
async def test_a_call_running_impossibly_long_is_abandoned(db, world, monkeypatch):
    call = world["call"]
    call.started_at = datetime.now(timezone.utc) - timedelta(
        minutes=reconciliation.ABANDON_AFTER_MINUTES + 5
    )
    _go_quiet(db, call)

    result = await reconciliation.run_once(db)

    assert result.abandoned == 1
    assert call.status is CallStatus.FAILED
    assert call.outcome is CallOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_an_abandoned_call_does_not_damage_the_caller_id(db, world, monkeypatch):
    """An outcome the platform never observed must not count against the
    number's answer rate."""
    from app.services import reputation

    call, number = world["call"], world["number"]
    call.started_at = datetime.now(timezone.utc) - timedelta(
        minutes=reconciliation.ABANDON_AFTER_MINUTES + 5
    )
    _go_quiet(db, call)

    await reconciliation.run_once(db)

    attempts, _connected = reputation.measure_answer_rate(db, number.id)
    assert attempts == 0, "an unobserved outcome is excluded from the denominator"


@pytest.mark.asyncio
async def test_a_recent_unaccepted_call_is_given_time(db, world, monkeypatch):
    call = world["call"]
    call.provider_call_id = None
    call.status = CallStatus.QUEUED
    call.started_at = None
    call.queued_at = datetime.now(timezone.utc) - timedelta(seconds=60)
    _go_quiet(db, call)

    result = await reconciliation.run_once(db)

    assert result.abandoned == 0
    assert call.status is CallStatus.QUEUED

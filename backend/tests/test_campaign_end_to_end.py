"""The campaign loop, end to end.

This is the test that FAB-07 turns on: an operator uploads a list, starts a
campaign, and the platform calls the contacts — placing calls, charging for
them, scoring the caller ID, retrying what deserves a retry, and stopping.

The provider is a stub, because the assertion is about the engine, not about
Vapi's HTTP. Everything else is real: real claiming, real pacing, real
billing arithmetic, real outcome classification, real lead state machine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from app.models import (
    Call,
    CallOutcome,
    CallStatus,
    Campaign,
    CampaignLead,
    CampaignStatus,
    Customer,
    LeadStatus,
    NumberReputationEvent,
    PhoneNumber,
    Provider,
    Role,
    Transaction,
    TransactionStatus,
    Wallet,
)
from app.providers.base import CallSnapshot, PlacedCall
from app.services import billing, calls as call_service, dialer, reputation


# ------------------------------------------------------------------ the stub
@dataclass
class StubProvider:
    """Records what it was asked to dial and returns a scripted result."""

    name: Provider = Provider.SIGNALWIRE
    uses_owned_caller_id: bool = True
    placed: list[Any] = field(default_factory=list)
    fail_with: Exception | None = None
    _counter: int = 0

    async def place_call(self, request):
        if self.fail_with is not None:
            raise self.fail_with
        self.placed.append(request)
        self._counter += 1
        return PlacedCall(
            provider_call_id=f"stub-call-{self._counter}",
            status=CallStatus.RINGING,
            raw={"id": f"stub-call-{self._counter}"},
        )

    async def fetch_call(self, provider_call_id):  # pragma: no cover - unused here
        return CallSnapshot(provider_call_id=provider_call_id, status=CallStatus.COMPLETED)

    async def cancel_call(self, provider_call_id):  # pragma: no cover
        return True

    def parse_webhook(self, payload):  # pragma: no cover
        return None


@pytest.fixture
def stub(monkeypatch):
    provider = StubProvider()
    monkeypatch.setattr(
        call_service, "get_voice_provider", lambda db, tenant_id, prov: provider
    )
    return provider


# ---------------------------------------------------------------- the fixture
@pytest.fixture
def campaign_world(db, tenant_factory, user_factory):
    """An organisation with credit, a caller ID, a campaign and five contacts."""
    tenant = tenant_factory("Solar Co")
    owner = user_factory(tenant, Role.ADMIN)

    wallet = billing.get_or_create_wallet(db, tenant_id=tenant.id, user_id=owner.id)
    wallet.balance = Decimal("50.0000")

    caller_id = PhoneNumber(
        tenant_id=tenant.id,
        provider=Provider.SIGNALWIRE,
        phone_number="+61345178340",
        country="AU",
    )
    db.add(caller_id)

    campaign = Campaign(
        tenant_id=tenant.id,
        name="Spring outreach",
        provider=Provider.SIGNALWIRE,
        status=CampaignStatus.RUNNING,
        created_by_user_id=owner.id,
        agent_prompt="You are booking solar audits.",
        # Always open, so the test asserts the engine rather than the clock.
        calling_window_start=time(0, 0),
        calling_window_end=time(23, 59),
        calling_days=[1, 2, 3, 4, 5, 6, 7],
        default_timezone="Australia/Sydney",
        max_concurrent_calls=10,
        calls_per_minute=60,
        max_attempts=3,
        retry_backoff_minutes=30,
    )
    db.add(campaign)
    db.flush()

    leads = []
    for index in range(5):
        contact = Customer(
            tenant_id=tenant.id,
            external_id=f"LEAD-{index}",
            first_name="Contact",
            last_name=str(index),
            phone_raw=f"+61406511{980 + index}",
            phone_e164=f"+61406511{980 + index}",
            timezone="Australia/Sydney",
        )
        db.add(contact)
        db.flush()
        lead = CampaignLead(
            tenant_id=tenant.id, campaign_id=campaign.id, customer_id=contact.id
        )
        db.add(lead)
        leads.append(lead)
    db.flush()

    return {
        "tenant": tenant,
        "owner": owner,
        "wallet": wallet,
        "caller_id": caller_id,
        "campaign": campaign,
        "leads": leads,
    }


def _complete(db, call: Call, *, reason: str, duration: int) -> None:
    """Simulate the provider's end-of-call callback."""
    call_service.apply_snapshot(
        db,
        call=call,
        snapshot=CallSnapshot(
            provider_call_id=call.provider_call_id,
            status=CallStatus.COMPLETED,
            ended_reason=reason,
            duration_seconds=duration,
            ended_at=datetime.now(timezone.utc),
            transcript="Assistant: Hello.\nCaller: Hi." if duration else None,
        ),
    )
    db.flush()


# ========================================================== the loop actually runs
@pytest.mark.asyncio
async def test_a_running_campaign_dials_its_leads(db, campaign_world, stub):
    """The headline defect: this previously placed zero calls, forever."""
    result = await dialer.run_once(db, worker_id="w1", batch_size=10)

    assert result.dialled == 5
    assert len(stub.placed) == 5

    calls = db.query(Call).all()
    assert len(calls) == 5
    assert {c.to_number for c in calls} == {
        f"+61406511{980 + i}" for i in range(5)
    }
    assert all(c.from_number == "+61345178340" for c in calls)
    assert all(c.provider_call_id.startswith("stub-call-") for c in calls)


@pytest.mark.asyncio
async def test_a_paused_campaign_dials_nothing(db, campaign_world, stub):
    campaign_world["campaign"].status = CampaignStatus.PAUSED
    db.flush()

    result = await dialer.run_once(db, worker_id="w1", batch_size=10)

    assert result.dialled == 0
    assert stub.placed == []


@pytest.mark.asyncio
async def test_the_agent_prompt_reaches_the_provider_with_contact_data_as_variables(
    db, campaign_world, stub
):
    await dialer.run_once(db, worker_id="w1", batch_size=1)

    request = stub.placed[0]
    assert request.agent.prompt == "You are booking solar audits."
    # Contact data travels as variables, never spliced into the prompt.
    assert "Contact" not in request.agent.prompt
    assert request.agent.context["contact_first_name"] == "Contact"
    assert request.agent.context["campaign_name"] == "Spring outreach"


# ================================================================ money is real
@pytest.mark.asyncio
async def test_credit_is_held_at_dial_and_settled_on_the_real_duration(
    db, campaign_world, stub
):
    await dialer.run_once(db, worker_id="w1", batch_size=1)

    wallet = campaign_world["wallet"]
    db.refresh(wallet)
    assert wallet.balance == Decimal("49.5000"), "one call's credit is held"

    call = db.query(Call).one()
    _complete(db, call, reason="customer-ended-call", duration=150)

    db.refresh(wallet)
    assert call.outcome is CallOutcome.ANSWERED_HUMAN
    assert call.cost_credits == Decimal("1.5000"), "three minutes at the per-minute rate"
    assert wallet.balance == Decimal("48.5000")

    transaction = db.query(Transaction).one()
    assert transaction.status is TransactionStatus.COMPLETED


@pytest.mark.asyncio
async def test_an_unanswered_call_costs_nothing(db, campaign_world, stub):
    await dialer.run_once(db, worker_id="w1", batch_size=1)
    call = db.query(Call).one()

    _complete(db, call, reason="customer-did-not-answer", duration=0)

    db.refresh(campaign_world["wallet"])
    assert call.outcome is CallOutcome.NO_ANSWER
    assert campaign_world["wallet"].balance == Decimal("50.0000")


@pytest.mark.asyncio
async def test_dialling_stops_when_credit_runs_out(db, campaign_world, stub):
    campaign_world["wallet"].balance = Decimal("1.0000")  # enough for two holds
    db.flush()

    result = await dialer.run_once(db, worker_id="w1", batch_size=10)

    assert result.dialled == 2
    assert len(stub.placed) == 2
    unfunded = [
        lead
        for lead in db.query(CampaignLead).all()
        if lead.status_reason == dialer.SkipReason.NO_CREDIT
    ]
    assert unfunded, "the remaining leads explain why they were not dialled"
    assert all(lead.next_attempt_at is not None for lead in unfunded)


# ============================================================== lead lifecycle
@pytest.mark.asyncio
async def test_reaching_a_person_completes_the_lead(db, campaign_world, stub):
    await dialer.run_once(db, worker_id="w1", batch_size=1)
    call = db.query(Call).one()

    _complete(db, call, reason="customer-ended-call", duration=90)

    lead = db.get(CampaignLead, call.lead_id)
    assert lead.status is LeadStatus.COMPLETED
    assert lead.last_outcome is CallOutcome.ANSWERED_HUMAN
    assert lead.next_attempt_at is None
    assert lead.claimed_by is None


@pytest.mark.asyncio
async def test_a_busy_line_is_retried_with_backoff(db, campaign_world, stub):
    await dialer.run_once(db, worker_id="w1", batch_size=1)
    call = db.query(Call).one()

    _complete(db, call, reason="customer-busy", duration=0)

    lead = db.get(CampaignLead, call.lead_id)
    assert lead.status is LeadStatus.PENDING
    assert lead.attempt_count == 1
    assert lead.next_attempt_at > datetime.now(timezone.utc)
    assert "Retrying" in lead.status_reason


@pytest.mark.asyncio
async def test_an_invalid_number_is_not_retried(db, campaign_world, stub):
    """Dialling a disconnected number three more times helps nobody."""
    await dialer.run_once(db, worker_id="w1", batch_size=1)
    call = db.query(Call).one()

    _complete(db, call, reason="unallocated_number", duration=0)

    lead = db.get(CampaignLead, call.lead_id)
    assert lead.status is LeadStatus.COMPLETED
    assert lead.next_attempt_at is None


@pytest.mark.asyncio
async def test_a_lead_is_exhausted_after_the_campaigns_attempt_limit(
    db, campaign_world, stub
):
    campaign = campaign_world["campaign"]
    campaign.max_attempts = 2
    db.flush()

    # Follow one specific lead: park the others so each pass picks this one.
    tracked = campaign_world["leads"][0]
    for other in campaign_world["leads"][1:]:
        other.status = LeadStatus.CANCELLED
    db.flush()

    for expected_attempt in (1, 2):
        await dialer.run_once(db, worker_id="w1", batch_size=5)
        call = (
            db.query(Call)
            .filter(Call.lead_id == tracked.id)
            .order_by(Call.id.desc())
            .first()
        )
        assert call is not None, f"pass {expected_attempt} placed no call"
        _complete(db, call, reason="customer-did-not-answer", duration=0)
        db.refresh(tracked)
        assert tracked.attempt_count == expected_attempt
        # Make the retry due immediately so the next pass picks it up.
        tracked.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.flush()

    assert tracked.status is LeadStatus.EXHAUSTED
    assert "2 attempts" in tracked.status_reason


# ========================================================== reputation feedback
@pytest.mark.asyncio
async def test_completed_calls_become_reputation_evidence(db, campaign_world, stub):
    await dialer.run_once(db, worker_id="w1", batch_size=5)

    for index, call in enumerate(db.query(Call).all()):
        _complete(
            db,
            call,
            reason="customer-ended-call" if index < 3 else "customer-did-not-answer",
            duration=60 if index < 3 else 0,
        )

    caller_id = campaign_world["caller_id"]
    events = (
        db.query(NumberReputationEvent)
        .filter_by(phone_number_id=caller_id.id)
        .all()
    )
    assert len(events) == 5, "every completed call leaves evidence"

    attempts, connected = reputation.measure_answer_rate(db, caller_id.id)
    assert (attempts, connected) == (5, 3)


@pytest.mark.asyncio
async def test_the_number_is_still_unscored_on_a_thin_sample(db, campaign_world, stub):
    """Five calls is not a reputation. The old code would have reported 100."""
    await dialer.run_once(db, worker_id="w1", batch_size=5)
    for call in db.query(Call).all():
        _complete(db, call, reason="customer-did-not-answer", duration=0)

    result = reputation.evaluate(db, campaign_world["caller_id"])
    assert result.score is None
    assert "Not enough calls" in result.reasons[0]


# ================================================================== completion
@pytest.mark.asyncio
async def test_a_campaign_completes_when_no_lead_remains_dialable(
    db, campaign_world, stub
):
    await dialer.run_once(db, worker_id="w1", batch_size=10)
    for call in db.query(Call).all():
        _complete(db, call, reason="customer-ended-call", duration=60)

    await dialer.run_once(db, worker_id="w1", batch_size=10)

    campaign = campaign_world["campaign"]
    db.refresh(campaign)
    assert campaign.status is CampaignStatus.COMPLETED
    assert campaign.completed_at is not None


@pytest.mark.asyncio
async def test_a_provider_refusal_releases_the_hold_and_reschedules(
    db, campaign_world, stub
):
    from app.core.errors import ProviderError

    stub.fail_with = ProviderError(
        "SignalWire rejected the request.", provider="SignalWire"
    )

    result = await dialer.run_once(db, worker_id="w1", batch_size=1)

    assert result.dialled == 0
    db.refresh(campaign_world["wallet"])
    assert campaign_world["wallet"].balance == Decimal("50.0000"), (
        "a refused call must not hold the tenant's credit"
    )

    lead = db.query(CampaignLead).filter(CampaignLead.status_reason.is_not(None)).first()
    assert lead.status is LeadStatus.PENDING
    assert lead.next_attempt_at is not None


@pytest.mark.asyncio
async def test_a_late_status_update_cannot_reopen_a_finished_call(
    db, campaign_world, stub
):
    """Providers deliver updates out of order; a completed call must stay done."""
    await dialer.run_once(db, worker_id="w1", batch_size=1)
    call = db.query(Call).one()
    _complete(db, call, reason="customer-ended-call", duration=60)

    balance_after = db.get(Wallet, campaign_world["wallet"].id).balance

    call_service.apply_snapshot(
        db,
        call=call,
        snapshot=CallSnapshot(
            provider_call_id=call.provider_call_id, status=CallStatus.IN_PROGRESS
        ),
    )

    assert call.status is CallStatus.COMPLETED
    assert db.get(Wallet, campaign_world["wallet"].id).balance == balance_after
    assert db.query(Transaction).count() == 1


# ================================================== what reaches the provider
@pytest.mark.asyncio
async def test_the_campaigns_voice_reaches_the_provider_on_a_real_dial(
    db, campaign_world, stub
):
    """The voice must survive the whole dial, not just the resolver.

    ``resolve_agent`` set the voice and ``dial_lead`` then rebuilt the agent
    spec by hand to attach contact context — silently dropping it. Every voice
    test passed, because they all stopped at the resolver; no campaign call
    ever carried the voice an operator had chosen.
    """
    campaign = campaign_world["campaign"]
    lead = campaign_world["leads"][0]
    campaign.voice_settings = {
        "voice_id": "Rachel",
        "model": "eleven_flash_v2_5",
        "language": "en-AU",
    }
    db.flush()

    assert await dialer.dial_lead(db, lead=lead, campaign=campaign) is True

    request = stub.placed[-1]
    assert request.agent.voice is not None, "the chosen voice never reached the provider"
    assert request.agent.voice.voice_id == "Rachel"
    assert request.agent.voice.model == "eleven_flash_v2_5"
    assert request.agent.voice.language == "en-AU"
    # And the contact context the rebuild existed to add is still there.
    assert request.agent.context["campaign_name"] == campaign.name

"""Caller-ID reputation scoring.

FAB-03: the previous score was computed from a constant 85% answer rate and a
constant "A (Full)" attestation, and drove an automated workflow that released
live numbers and bought replacements.

The properties asserted here are the ones that make the score trustworthy
enough to spend money on: it refuses to score without evidence, it never
credits an unmeasured attestation, and a platform outage cannot destroy it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import (
    Attestation,
    Call,
    CallOutcome,
    CallStatus,
    Customer,
    HealthStatus,
    PhoneNumber,
    Provider,
    ReputationEventType,
)
from app.services import reputation as rep


@pytest.fixture
def number(db, tenant_factory):
    tenant = tenant_factory()
    phone = PhoneNumber(
        tenant_id=tenant.id,
        provider=Provider.TWILIO,
        phone_number=f"+6134517{tenant.id:04d}",
        country="AU",
    )
    db.add(phone)
    db.flush()
    return phone


def _add_calls(db, number: PhoneNumber, *, outcome: CallOutcome, count: int, days_ago: int = 1):
    ended = datetime.now(timezone.utc) - timedelta(days=days_ago)
    for index in range(count):
        db.add(
            Call(
                tenant_id=number.tenant_id,
                provider=number.provider,
                provider_call_id=f"{number.id}-{outcome.value}-{index}-{days_ago}",
                from_number_id=number.id,
                from_number=number.phone_number,
                to_number="+61406511984",
                status=CallStatus.COMPLETED,
                outcome=outcome,
                ended_at=ended,
                duration_seconds=45 if outcome.is_connected else 0,
            )
        )
    db.flush()


# =================================================== refusing to invent a score
def test_a_brand_new_number_is_not_scored(db, number):
    """The regression: an unused number previously read 100 / Healthy."""
    result = rep.evaluate(db, number)

    assert result.score is None
    assert result.status is HealthStatus.UNKNOWN
    assert number.answer_rate is None
    assert "Not enough calls" in result.reasons[0]


def test_a_thin_sample_is_still_not_scored(db, number):
    """One unanswered call out of three is not a 0% answer rate."""
    _add_calls(db, number, outcome=CallOutcome.NO_ANSWER, count=3)
    result = rep.evaluate(db, number)

    assert result.score is None
    assert result.inputs.attempts == 3
    assert result.inputs.adjusted_answer_rate is None


def test_a_sufficient_sample_is_scored(db, number):
    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=20)
    _add_calls(db, number, outcome=CallOutcome.NO_ANSWER, count=20, days_ago=2)

    result = rep.evaluate(db, number)

    assert result.score is not None
    assert result.inputs.attempts == 40
    assert result.inputs.connected == 20
    assert number.scored_attempts == 40


# ====================================================== measurement is honest
def test_answer_rate_comes_from_recorded_calls_not_a_default(db, number):
    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=10)
    _add_calls(db, number, outcome=CallOutcome.NO_ANSWER, count=30, days_ago=2)

    attempts, connected = rep.measure_answer_rate(db, number.id)

    assert (attempts, connected) == (40, 10)
    assert abs((connected / attempts) - 0.25) < 1e-9
    assert connected / attempts != 0.85, "the fabricated default must be gone"


def test_voicemail_counts_as_reaching_the_destination(db, number):
    _add_calls(db, number, outcome=CallOutcome.VOICEMAIL, count=40)
    attempts, connected = rep.measure_answer_rate(db, number.id)
    assert (attempts, connected) == (40, 40)


def test_provider_outages_cannot_destroy_a_score(db, number):
    """A Vapi failure is a fact about the platform, not about the number."""
    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=30)
    baseline = rep.evaluate(db, number).score

    _add_calls(db, number, outcome=CallOutcome.PROVIDER_ERROR, count=200, days_ago=2)
    after_outage = rep.evaluate(db, number)

    assert after_outage.score == baseline
    assert after_outage.inputs.attempts == 30, "faults stay out of the denominator"


def test_calls_outside_the_window_are_ignored(db, number):
    _add_calls(db, number, outcome=CallOutcome.NO_ANSWER, count=50, days_ago=120)
    result = rep.evaluate(db, number)
    assert result.inputs.attempts == 0
    assert result.score is None


# ================================================= statistical reasonableness
def test_shrinkage_protects_a_small_sample_and_yields_to_a_large_one():
    baseline = 0.30

    thin = rep.shrink_toward_baseline(connected=0, attempts=5, baseline=baseline)
    assert thin > 0.2, "five bad calls must not read as a 0% number"

    thick = rep.shrink_toward_baseline(connected=0, attempts=500, baseline=baseline)
    assert thick < 0.02, "five hundred bad calls is real evidence"


def test_a_number_matching_its_organisations_baseline_is_healthy(db, number):
    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=20)
    _add_calls(db, number, outcome=CallOutcome.NO_ANSWER, count=20, days_ago=2)

    result = rep.evaluate(db, number)
    assert result.status is HealthStatus.HEALTHY


def test_a_number_far_below_its_organisations_baseline_is_penalised(db, tenant_factory):
    """Judged against the tenant's own norm, not an absolute target that would
    be wrong for their industry."""
    tenant = tenant_factory()
    good = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.TWILIO, phone_number="+61345170001"
    )
    bad = PhoneNumber(
        tenant_id=tenant.id, provider=Provider.TWILIO, phone_number="+61345170002"
    )
    db.add_all([good, bad])
    db.flush()

    _add_calls(db, good, outcome=CallOutcome.ANSWERED_HUMAN, count=80)
    _add_calls(db, bad, outcome=CallOutcome.NO_ANSWER, count=80, days_ago=2)

    baseline = rep.tenant_baseline_answer_rate(db, tenant.id)
    assert baseline > 0.4, "the organisation's own norm is high"

    good_result = rep.evaluate(db, good)
    bad_result = rep.evaluate(db, bad)

    assert bad_result.score < good_result.score
    assert bad_result.status in (HealthStatus.WARNING, HealthStatus.HIGH_RISK, HealthStatus.FLAGGED)
    assert any("average" in reason for reason in bad_result.reasons)


# ============================================================== attestation
def test_attestation_defaults_to_unknown_and_is_not_credited(db, number):
    """The literal "A (Full)" default is gone; nothing grants attestation
    credit without a carrier reading."""
    assert number.attestation is Attestation.UNKNOWN

    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=40)
    result = rep.evaluate(db, number)

    assert result.inputs.attestation is Attestation.UNKNOWN
    assert any("not been confirmed" in reason for reason in result.reasons)


def test_a_recorded_attestation_carries_its_provenance(db, number):
    rep.record_attestation(
        db, number=number, level=Attestation.A, source="twilio.lookups.v2"
    )

    assert number.attestation is Attestation.A
    assert number.attestation_source == "twilio.lookups.v2"
    assert number.attestation_checked_at is not None

    events = db.query(rep.NumberReputationEvent).filter_by(
        phone_number_id=number.id, event_type=ReputationEventType.ATTESTATION_CHECK
    ).all()
    assert len(events) == 1
    assert events[0].detail["attestation"] == "A"


def test_a_stale_attestation_decays_to_unknown(db, number):
    rep.record_attestation(db, number=number, level=Attestation.A, source="twilio.lookups.v2")
    number.attestation_checked_at = datetime.now(timezone.utc) - timedelta(days=60)
    db.flush()

    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=40)
    result = rep.evaluate(db, number)

    assert result.inputs.attestation is Attestation.UNKNOWN
    assert not result.inputs.attestation_is_current


def test_gateway_attestation_reduces_the_score(db, number):
    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=40)
    clean = rep.evaluate(db, number).score

    rep.record_attestation(db, number=number, level=Attestation.C, source="twilio.lookups.v2")
    penalised = rep.evaluate(db, number).score

    assert penalised < clean


# =================================================== categorical bad signals
def test_a_carrier_block_flags_the_number_regardless_of_answer_rate(db, number):
    """A blocked call means calls are already being stopped; that is not a
    gradual signal."""
    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=40)
    assert rep.evaluate(db, number).status is HealthStatus.HEALTHY

    rep.record_event(
        db,
        number=number,
        event_type=ReputationEventType.CARRIER_BLOCK,
        source="twilio",
    )
    assert rep.evaluate(db, number).status is HealthStatus.FLAGGED


def test_repeated_complaints_flag_the_number(db, number):
    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=40)
    for _ in range(3):
        rep.record_event(
            db,
            number=number,
            event_type=ReputationEventType.SPAM_COMPLAINT,
            source="operator:1",
        )

    result = rep.evaluate(db, number)
    assert result.status is HealthStatus.FLAGGED
    assert result.inputs.spam_complaints == 3


def test_complaints_age_out(db, number):
    _add_calls(db, number, outcome=CallOutcome.ANSWERED_HUMAN, count=40)
    event = rep.record_event(
        db, number=number, event_type=ReputationEventType.SPAM_COMPLAINT, source="operator:1"
    )
    event.occurred_at = datetime.now(timezone.utc) - timedelta(days=200)
    db.flush()

    result = rep.evaluate(db, number)
    assert result.inputs.spam_complaints == 0


def test_a_blocked_call_outcome_records_a_blocking_event(db, number):
    """The signal that was previously never recorded at all."""
    customer = Customer(
        tenant_id=number.tenant_id,
        external_id="C-1",
        first_name="Test",
        last_name="Contact",
        phone_raw="+61406511984",
        phone_e164="+61406511984",
    )
    db.add(customer)
    db.flush()

    call = Call(
        tenant_id=number.tenant_id,
        provider=Provider.TWILIO,
        provider_call_id="blocked-1",
        from_number_id=number.id,
        customer_id=customer.id,
        to_number="+61406511984",
        status=CallStatus.FAILED,
        outcome=CallOutcome.CARRIER_BLOCKED,
        ended_at=datetime.now(timezone.utc),
    )
    db.add(call)
    db.flush()

    rep.record_call_outcome(db, call=call)

    assert rep.count_recent_events(db, number.id, ReputationEventType.CARRIER_BLOCK) == 1
    assert rep.count_recent_events(db, number.id, ReputationEventType.CALL_OUTCOME) == 1


def test_every_score_is_explained_to_the_operator(db, number):
    _add_calls(db, number, outcome=CallOutcome.NO_ANSWER, count=60)
    result = rep.evaluate(db, number)

    assert result.reasons, "a score with no explanation is not actionable"
    assert rep.describe(result)
    for reason in result.reasons:
        assert reason.endswith(".")

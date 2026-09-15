"""Caller-ID reputation, computed from recorded evidence.

FAB-03 in the audit. The previous scorer read three inputs: ``answer_rate``,
which defaulted to 85.0 and was never written by any code path;
``stir_shaken_status``, which defaulted to the literal ``"A (Full)"`` and was
never read from a carrier; and ``call_blocking_events``, never incremented.
Only ``spam_complaints`` moved, and only when someone clicked a button inside
the platform's own dashboard. The score that resulted was a constant, and it
drove an automated workflow that released live numbers and bought replacements.

What replaces it:

* **Answer rate is measured.** Computed from ``calls`` rows over a rolling
  window, using the shared outcome classifier. Platform faults are excluded
  from the denominator, so a Vapi outage cannot destroy a number's score.
* **Statistical honesty.** A number with four calls has no meaningful answer
  rate. Below a minimum sample the rate is reported as unknown and contributes
  nothing to the score, rather than letting one unanswered call read as 0%.
  Above it, the rate is shrunk toward the tenant's own baseline in proportion
  to sample size (a standard empirical-Bayes adjustment), so a new number is
  not condemned by a thin run of bad luck.
* **Attestation is read or unknown.** Only a carrier lookup sets it, and the
  lookup's source and timestamp are stored beside it. A stale reading decays to
  unknown rather than being trusted indefinitely.
* **Every score is reconstructable.** The inputs are rows in
  ``number_reputation_events``; the cache on ``phone_numbers`` is derived.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import Select, case, func, select
from sqlalchemy.orm import Session

from app.models.calling import Call
from app.models.enums import (
    Attestation,
    CallOutcome,
    HealthStatus,
    NumberStatus,
    ReputationEventType,
)
from app.models.telephony import NumberReputationEvent, PhoneNumber

logger = logging.getLogger(__name__)

#: Rolling window over which behaviour is judged. Long enough to accumulate a
#: sample, short enough that a number's recent behaviour dominates.
SCORING_WINDOW_DAYS = 30

#: Below this many delivered attempts the answer rate is not reported. Chosen
#: so the 95% confidence interval on a proportion is narrower than the width of
#: one health band; fewer calls than this cannot distinguish "healthy" from
#: "at risk".
MIN_ATTEMPTS_FOR_RATE = 30

#: Strength of the shrinkage toward the baseline, in pseudo-observations.
SHRINKAGE_STRENGTH = 25

#: Fallback baseline when a tenant has no history of its own to compare with.
#: Industry outbound answer rates for cold contact sit well below half.
DEFAULT_BASELINE_ANSWER_RATE = 0.30

#: Outcomes that belong in the answer-rate denominator: a delivered dial
#: attempt says something about the caller ID. Platform faults do not.
COUNTABLE_OUTCOMES = tuple(
    outcome.value for outcome in CallOutcome if outcome.counts_toward_answer_rate
)
#: Outcomes where the call reached the destination.
CONNECTED_OUTCOMES = tuple(
    outcome.value for outcome in CallOutcome if outcome.is_connected
)

#: An attestation reading older than this is no longer evidence.
ATTESTATION_TTL_DAYS = 14

#: Complaints and blocks age out: a number that behaved badly two months ago
#: and well since should recover.
COMPLAINT_WINDOW_DAYS = 90


@dataclass(frozen=True)
class ReputationInputs:
    """Everything the score is computed from, so it can be shown to an operator."""

    attempts: int
    connected: int
    raw_answer_rate: Optional[float]
    baseline_answer_rate: float
    adjusted_answer_rate: Optional[float]
    spam_complaints: int
    carrier_blocks: int
    attestation: Attestation
    attestation_is_current: bool

    @property
    def has_enough_data(self) -> bool:
        return self.attempts >= MIN_ATTEMPTS_FOR_RATE


@dataclass(frozen=True)
class ReputationScore:
    score: Optional[int]
    status: HealthStatus
    inputs: ReputationInputs
    #: Operator-facing sentences explaining what moved the score.
    reasons: tuple[str, ...]

    @property
    def is_confident(self) -> bool:
        return self.score is not None


# --------------------------------------------------------------- measurement
def _window_start(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def _scored_calls_query(phone_number_id: int, since: datetime) -> Select:
    """Calls that say something about how this caller ID is treated.

    Only terminal calls with an outcome that belongs in the denominator; a
    provider error is a fact about the platform, not about the number.
    """
    return select(
        func.count(Call.id).label("attempts"),
        func.sum(
            case((Call.outcome.in_(CONNECTED_OUTCOMES), 1), else_=0)
        ).label("connected"),
    ).where(
        Call.from_number_id == phone_number_id,
        Call.ended_at.is_not(None),
        Call.ended_at >= since,
        Call.outcome.in_(COUNTABLE_OUTCOMES),
    )


def measure_answer_rate(
    db: Session, phone_number_id: int, *, window_days: int = SCORING_WINDOW_DAYS
) -> tuple[int, int]:
    """(attempts, connected) over the window."""
    row = db.execute(_scored_calls_query(phone_number_id, _window_start(window_days))).one()
    return int(row.attempts or 0), int(row.connected or 0)


def tenant_baseline_answer_rate(
    db: Session, tenant_id: int, *, window_days: int = SCORING_WINDOW_DAYS
) -> float:
    """The tenant's own answer rate across all their numbers.

    A tenant calling warm inbound leads and one cold-calling a purchased list
    have legitimately different rates. Comparing a number against its own
    organisation's norm is what makes the score mean "this number is doing
    worse than our others" rather than "this industry is hard".
    """
    row = db.execute(
        select(
            func.count(Call.id),
            func.sum(case((Call.outcome.in_(CONNECTED_OUTCOMES), 1), else_=0)),
        ).where(
            Call.tenant_id == tenant_id,
            Call.ended_at.is_not(None),
            Call.ended_at >= _window_start(window_days),
            Call.outcome.in_(COUNTABLE_OUTCOMES),
        )
    ).one()

    attempts, reached = int(row[0] or 0), int(row[1] or 0)
    if attempts < MIN_ATTEMPTS_FOR_RATE:
        return DEFAULT_BASELINE_ANSWER_RATE
    return reached / attempts


def shrink_toward_baseline(
    *, connected: int, attempts: int, baseline: float, strength: int = SHRINKAGE_STRENGTH
) -> float:
    """Empirical-Bayes adjustment.

    With few observations the estimate stays near the baseline; as evidence
    accumulates it moves toward what this number actually did. This is what
    stops a new number being condemned by its first three unanswered calls.
    """
    if attempts <= 0:
        return baseline
    return (connected + strength * baseline) / (attempts + strength)


def count_recent_events(
    db: Session,
    phone_number_id: int,
    event_type: ReputationEventType,
    *,
    window_days: int = COMPLAINT_WINDOW_DAYS,
) -> int:
    return int(
        db.execute(
            select(func.count(NumberReputationEvent.id)).where(
                NumberReputationEvent.phone_number_id == phone_number_id,
                NumberReputationEvent.event_type == event_type,
                NumberReputationEvent.occurred_at >= _window_start(window_days),
            )
        ).scalar_one()
        or 0
    )


# ---------------------------------------------------------------- evaluation
def gather_inputs(db: Session, number: PhoneNumber) -> ReputationInputs:
    attempts, connected = measure_answer_rate(db, number.id)
    baseline = tenant_baseline_answer_rate(db, number.tenant_id)

    raw_rate = (connected / attempts) if attempts else None
    adjusted = (
        shrink_toward_baseline(connected=connected, attempts=attempts, baseline=baseline)
        if attempts >= MIN_ATTEMPTS_FOR_RATE
        else None
    )

    attestation_is_current = bool(
        number.attestation is not Attestation.UNKNOWN
        and number.attestation_checked_at is not None
        and number.attestation_checked_at >= _window_start(ATTESTATION_TTL_DAYS)
    )

    return ReputationInputs(
        attempts=attempts,
        connected=connected,
        raw_answer_rate=raw_rate,
        baseline_answer_rate=baseline,
        adjusted_answer_rate=adjusted,
        spam_complaints=count_recent_events(
            db, number.id, ReputationEventType.SPAM_COMPLAINT
        ),
        carrier_blocks=count_recent_events(db, number.id, ReputationEventType.CARRIER_BLOCK),
        attestation=number.attestation if attestation_is_current else Attestation.UNKNOWN,
        attestation_is_current=attestation_is_current,
    )


def score_from(inputs: ReputationInputs) -> ReputationScore:
    """Turn evidence into a 0-100 score, or decline to score it.

    Returning ``None`` is a legitimate and important result: a number with no
    call history has no reputation to report, and inventing 100 for it is what
    the previous implementation did.
    """
    reasons: list[str] = []

    if not inputs.has_enough_data and not inputs.spam_complaints and not inputs.carrier_blocks:
        return ReputationScore(
            score=None,
            status=HealthStatus.UNKNOWN,
            inputs=inputs,
            reasons=(
                f"Not enough calls yet to judge this number "
                f"({inputs.attempts} of {MIN_ATTEMPTS_FOR_RATE} needed).",
            ),
        )

    score = 100.0

    if inputs.adjusted_answer_rate is not None:
        # Penalty is proportional to how far below the organisation's own
        # baseline this number performs, not against an absolute target that
        # would be wrong for someone's industry.
        shortfall = max(0.0, inputs.baseline_answer_rate - inputs.adjusted_answer_rate)
        relative = shortfall / max(inputs.baseline_answer_rate, 0.05)
        penalty = min(45.0, relative * 60.0)
        if penalty >= 1:
            score -= penalty
            reasons.append(
                f"Answering at {inputs.adjusted_answer_rate:.0%} against your "
                f"{inputs.baseline_answer_rate:.0%} average across {inputs.attempts} calls."
            )

    if inputs.spam_complaints:
        penalty = min(45.0, inputs.spam_complaints * 15.0)
        score -= penalty
        reasons.append(
            f"{inputs.spam_complaints} spam complaint"
            f"{'s' if inputs.spam_complaints != 1 else ''} in the last "
            f"{COMPLAINT_WINDOW_DAYS} days."
        )

    if inputs.carrier_blocks:
        penalty = min(40.0, inputs.carrier_blocks * 20.0)
        score -= penalty
        reasons.append(
            f"{inputs.carrier_blocks} call"
            f"{'s' if inputs.carrier_blocks != 1 else ''} blocked by a carrier."
        )

    if inputs.attestation is Attestation.B:
        score -= 10
        reasons.append("Carrier signs this number with partial (B) attestation.")
    elif inputs.attestation is Attestation.C:
        score -= 25
        reasons.append("Carrier signs this number with gateway (C) attestation.")
    elif not inputs.attestation_is_current:
        reasons.append("Attestation has not been confirmed with the carrier recently.")

    final = int(max(0, min(100, round(score))))
    return ReputationScore(
        score=final, status=_status_for(final, inputs), inputs=inputs, reasons=tuple(reasons)
    )


def _status_for(score: int, inputs: ReputationInputs) -> HealthStatus:
    # A carrier block or repeated complaints is a categorical signal, not a
    # gradual one: it means calls are already being stopped.
    if inputs.carrier_blocks >= 1 or inputs.spam_complaints >= 3:
        return HealthStatus.FLAGGED
    if score >= 80:
        return HealthStatus.HEALTHY
    if score >= 60:
        return HealthStatus.WARNING
    if score >= 40:
        return HealthStatus.HIGH_RISK
    return HealthStatus.FLAGGED


def evaluate(db: Session, number: PhoneNumber, *, persist: bool = True) -> ReputationScore:
    """Score a number and refresh its cached health fields."""
    result = score_from(gather_inputs(db, number))
    if not persist:
        return result

    number.health_score = result.score
    number.health_status = (
        HealthStatus.RETIRED if number.status is NumberStatus.RETIRED else result.status
    )
    number.answer_rate = result.inputs.adjusted_answer_rate
    number.scored_attempts = result.inputs.attempts
    number.spam_complaints = result.inputs.spam_complaints
    number.carrier_block_events = result.inputs.carrier_blocks
    number.health_evaluated_at = datetime.now(timezone.utc)
    db.flush()
    return result


# --------------------------------------------------------------- event intake
def record_event(
    db: Session,
    *,
    number: PhoneNumber,
    event_type: ReputationEventType,
    source: str,
    call_id: Optional[int] = None,
    detail: Optional[dict] = None,
) -> NumberReputationEvent:
    """Append evidence. Every score must trace back to rows written here."""
    event = NumberReputationEvent(
        tenant_id=number.tenant_id,
        phone_number_id=number.id,
        event_type=event_type,
        source=source,
        call_id=call_id,
        detail=detail,
        occurred_at=datetime.now(timezone.utc),
    )
    db.add(event)
    db.flush()
    return event


def record_call_outcome(db: Session, *, call: Call) -> None:
    """Fold a completed call into its caller ID's evidence.

    Also promotes a carrier-blocked outcome into a blocking event, which is the
    signal that was previously never recorded at all.
    """
    if call.from_number_id is None or call.outcome is None:
        return

    number = db.get(PhoneNumber, call.from_number_id)
    if number is None:
        return

    record_event(
        db,
        number=number,
        event_type=ReputationEventType.CALL_OUTCOME,
        source=call.provider.value,
        call_id=call.id,
        detail={
            "outcome": call.outcome.value,
            "ended_reason": call.provider_ended_reason,
            "duration_seconds": call.duration_seconds,
        },
    )

    if call.outcome is CallOutcome.CARRIER_BLOCKED:
        record_event(
            db,
            number=number,
            event_type=ReputationEventType.CARRIER_BLOCK,
            source=call.provider.value,
            call_id=call.id,
            detail={"ended_reason": call.provider_ended_reason},
        )


def record_attestation(
    db: Session, *, number: PhoneNumber, level: Attestation, source: str, detail: Optional[dict] = None
) -> None:
    """Store a carrier attestation reading, with its provenance."""
    number.attestation = level
    number.attestation_source = source
    number.attestation_checked_at = datetime.now(timezone.utc)
    record_event(
        db,
        number=number,
        event_type=ReputationEventType.ATTESTATION_CHECK,
        source=source,
        detail={"attestation": level.value, **(detail or {})},
    )


def describe(result: ReputationScore) -> str:
    """One sentence for a list view."""
    if result.score is None:
        return result.reasons[0] if result.reasons else "Not enough data to score this number."
    if not result.reasons:
        return "Performing in line with your other numbers."
    return " ".join(result.reasons)

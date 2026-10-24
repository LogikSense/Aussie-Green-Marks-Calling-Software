"""Call-outcome classification.

The property that matters commercially: the classifier must never report a
human conversation the provider did not evidence, and must never charge a
platform fault against a caller ID's reputation.
"""
from __future__ import annotations

import pytest

from app.models.enums import CallOutcome, CallStatus
from app.providers.outcomes import classify, describe


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("customer-ended-call", CallOutcome.ANSWERED_HUMAN),
        ("assistant-ended-call", CallOutcome.ANSWERED_HUMAN),
        ("assistant-said-end-call-phrase", CallOutcome.ANSWERED_HUMAN),
        ("customer-did-not-answer", CallOutcome.NO_ANSWER),
        ("customer-busy", CallOutcome.BUSY),
        ("voicemail", CallOutcome.VOICEMAIL),
        ("silence-timed-out", CallOutcome.CONNECTED),
        ("exceeded-max-duration", CallOutcome.CONNECTED),
        ("manually-canceled", CallOutcome.CANCELLED),
        ("misdialed-number", CallOutcome.INVALID_NUMBER),
        ("pipeline-error-openai-llm-failed", CallOutcome.PROVIDER_ERROR),
        ("vapifault-transport-never-connected", CallOutcome.PROVIDER_ERROR),
        # Telnyx
        ("user_busy", CallOutcome.BUSY),
        ("unallocated_number", CallOutcome.INVALID_NUMBER),
        ("normal_clearing", CallOutcome.CONNECTED),
        # Twilio / SignalWire
        ("no-answer", CallOutcome.NO_ANSWER),
        ("canceled", CallOutcome.CANCELLED),
    ],
)
def test_reason_codes_map_to_outcomes(reason, expected):
    assert classify(reason).outcome is expected


def test_carrier_completed_call_is_connected_not_a_human():
    """A carrier saying "completed" proves connection, not who answered."""
    result = classify("call.in-progress.twilio-completed-call")
    assert result.outcome is CallOutcome.CONNECTED
    assert result.outcome is not CallOutcome.ANSWERED_HUMAN
    assert result.outcome.is_connected


def test_answered_false_demotes_an_overconfident_reason():
    assert classify("customer-ended-call", answered=False).outcome is CallOutcome.NO_ANSWER


def test_zero_duration_cannot_be_a_conversation():
    assert classify("twilio-completed-call", duration_seconds=0).outcome is CallOutcome.NO_ANSWER
    assert classify("customer-ended-call", duration_seconds=0).outcome is CallOutcome.NO_ANSWER


def test_platform_faults_do_not_count_against_a_caller_id():
    provider_fault = classify("pipeline-error-openai-llm-failed").outcome
    assert not provider_fault.counts_toward_answer_rate

    cancelled = classify("manually-canceled").outcome
    assert not cancelled.counts_toward_answer_rate

    # Whereas a genuine non-answer does count: that is signal about the number.
    assert classify("customer-did-not-answer").outcome.counts_toward_answer_rate


def test_unknown_reasons_are_reported_as_unknown_not_invented():
    result = classify("some-reason-nobody-has-seen-before")
    assert result.outcome in (CallOutcome.UNKNOWN, CallOutcome.PROVIDER_ERROR)
    assert result.outcome is not CallOutcome.ANSWERED_HUMAN


def test_missing_reason_is_not_an_error():
    result = classify(None)
    assert result.outcome is CallOutcome.UNKNOWN
    assert result.status is CallStatus.COMPLETED


def test_labels_never_leak_raw_provider_codes():
    for reason in (
        "vapifault-transport-never-connected",
        "pipeline-error-openai-llm-failed",
        "call.in-progress.twilio-completed-call",
        "unallocated_number",
    ):
        label = describe(reason)
        assert reason not in label
        assert label.endswith(".")
        assert label[0].isupper()


def test_retryability_is_set_for_the_dialer():
    assert classify("customer-did-not-answer").retryable
    assert classify("customer-busy").retryable
    assert classify("voicemail").retryable
    # Reaching a person, or a number that cannot exist, ends the lead.
    assert not classify("customer-ended-call").retryable
    assert not classify("unallocated_number").retryable

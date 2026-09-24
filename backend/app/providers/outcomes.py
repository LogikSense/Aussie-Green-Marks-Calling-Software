"""Provider reason codes to normalised call outcomes.

Single source of truth. The webhook handlers, the call-sync path, the dialer's
retry policy, the reputation engine and the historical data migration all call
``classify``; none of them interprets a provider string on its own. Adding a
provider means extending the table here, not adding a branch somewhere new.

Two rules govern the mapping, and they are why the product can be trusted:

1. An outcome is only reported when the provider actually said so. A call that
   is known to have connected but whose answering party was never identified is
   ``CONNECTED``, not ``ANSWERED_HUMAN``.
2. Platform faults are never attributed to the recipient or the caller ID.
   ``PROVIDER_ERROR`` is excluded from answer-rate denominators so an outage
   cannot silently destroy a number's reputation score.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

from app.models.enums import CallOutcome, CallStatus, Provider


@dataclass(frozen=True)
class Classification:
    outcome: CallOutcome
    status: CallStatus
    #: Operator-facing sentence. Never a raw provider code.
    label: str
    #: True when retrying this number later could plausibly succeed.
    retryable: bool


def _c(outcome: CallOutcome, status: CallStatus, label: str, retryable: bool) -> Classification:
    return Classification(outcome=outcome, status=status, label=label, retryable=retryable)


ANSWERED = _c(CallOutcome.ANSWERED_HUMAN, CallStatus.COMPLETED, "The recipient answered and spoke with the agent.", False)
CONNECTED = _c(CallOutcome.CONNECTED, CallStatus.COMPLETED, "The call connected and completed.", False)
VOICEMAIL = _c(CallOutcome.VOICEMAIL, CallStatus.COMPLETED, "The call reached voicemail.", True)
NO_ANSWER = _c(CallOutcome.NO_ANSWER, CallStatus.COMPLETED, "The recipient did not answer.", True)
BUSY = _c(CallOutcome.BUSY, CallStatus.COMPLETED, "The recipient's line was busy.", True)
REJECTED = _c(CallOutcome.REJECTED, CallStatus.COMPLETED, "The recipient rejected the call.", True)
INVALID = _c(CallOutcome.INVALID_NUMBER, CallStatus.FAILED, "The destination number is not valid.", False)
BLOCKED = _c(CallOutcome.CARRIER_BLOCKED, CallStatus.FAILED, "A carrier blocked the call.", True)
PROVIDER_FAULT = _c(CallOutcome.PROVIDER_ERROR, CallStatus.FAILED, "The call failed because of a provider error.", True)
CANCELLED = _c(CallOutcome.CANCELLED, CallStatus.CANCELLED, "The call was cancelled before it completed.", True)
UNCLASSIFIED = _c(CallOutcome.UNKNOWN, CallStatus.COMPLETED, "The call ended.", True)
#: A human call that never reached the customer because the staff member's
#: own device did not pick up, declined, or could not be reached. Cancelled,
#: not "no answer": nobody dialled the customer, so it is not evidence about
#: the caller ID or the contact, and it is not billed.
AGENT_NO_ANSWER = _c(CallOutcome.CANCELLED, CallStatus.CANCELLED, "Your device did not answer, so the customer was not called.", True)
AGENT_DECLINED = _c(CallOutcome.CANCELLED, CallStatus.CANCELLED, "You declined the call, so the customer was not called.", True)
AGENT_UNREACHABLE = _c(CallOutcome.CANCELLED, CallStatus.CANCELLED, "Your device could not be reached, so the customer was not called.", True)

#: Exact provider reason codes. Checked before the pattern table.
_EXACT: dict[str, Classification] = {
    # --- Vapi -------------------------------------------------------------
    "customer-ended-call": ANSWERED,
    "assistant-ended-call": ANSWERED,
    "assistant-said-end-call-phrase": ANSWERED,
    "assistant-forwarded-call": ANSWERED,
    "customer-did-not-answer": NO_ANSWER,
    "customer-busy": BUSY,
    "customer-did-not-give-microphone-permission": REJECTED,
    "voicemail": VOICEMAIL,
    "assistant-said-message-and-hung-up": CONNECTED,
    "silence-timed-out": CONNECTED,
    "exceeded-max-duration": CONNECTED,
    "manually-canceled": CANCELLED,
    "phone-call-provider-closed-websocket": PROVIDER_FAULT,
    "assistant-not-found": PROVIDER_FAULT,
    "assistant-not-valid": PROVIDER_FAULT,
    "worker-shutdown": PROVIDER_FAULT,
    "db-error": PROVIDER_FAULT,
    "unknown-error": PROVIDER_FAULT,
    # --- The platform's own reasons for a human call's agent leg ------------
    "agent-no-answer": AGENT_NO_ANSWER,
    "agent-declined": AGENT_DECLINED,
    "agent-busy": AGENT_UNREACHABLE,
    "agent-failed": AGENT_UNREACHABLE,
    # --- Twilio / SignalWire compatibility call status --------------------
    "completed": CONNECTED,
    "answered": ANSWERED,
    "no-answer": NO_ANSWER,
    "busy": BUSY,
    "failed": PROVIDER_FAULT,
    "canceled": CANCELLED,
    "cancelled": CANCELLED,
    # --- Telnyx hangup causes ---------------------------------------------
    "normal_clearing": CONNECTED,
    "originator_cancel": CANCELLED,
    "user_busy": BUSY,
    "no_answer": NO_ANSWER,
    "call_rejected": REJECTED,
    "unallocated_number": INVALID,
    "invalid_number_format": INVALID,
    "no_route_destination": INVALID,
    "normal_temporary_failure": PROVIDER_FAULT,
    "recovery_on_timer_expire": PROVIDER_FAULT,
}

#: Substring patterns, evaluated in order. First match wins, so the specific
#: entries must precede the general ones.
_PATTERNS: tuple[tuple[re.Pattern[str], Classification], ...] = (
    (re.compile(r"voicemail"), VOICEMAIL),
    (re.compile(r"did-not-answer|no[-_]answer|timeout.*ring"), NO_ANSWER),
    (re.compile(r"busy"), BUSY),
    (re.compile(r"reject|declin|forbidden|blocked-by-user"), REJECTED),
    (re.compile(r"misdial|unallocated|invalid[-_]?number|does-not-exist|not-in-service"), INVALID),
    (re.compile(r"block|spam[-_]?label|stir|attestation-fail"), BLOCKED),
    # A carrier-completed call was answered; the answering party is unknown.
    (re.compile(r"(twilio|sip|vonage|telnyx)-completed-call|completed-call|normal[-_]clearing"), CONNECTED),
    (re.compile(r"customer-ended|assistant-ended|said-end-call"), ANSWERED),
    (re.compile(r"cancel"), CANCELLED),
    (
        re.compile(r"failed-to-connect|not[-_]routable|no[-_]route|unreachable|network"),
        PROVIDER_FAULT,
    ),
    (re.compile(r"vapifault|providerfault|pipeline|websocket|fault|error|failure|failed"), PROVIDER_FAULT),
)


def classify(
    reason: Optional[str],
    *,
    provider: Optional[Provider] = None,
    status: Optional[str] = None,
    answered: Optional[bool] = None,
    duration_seconds: Optional[int] = None,
) -> Classification:
    """Normalise a provider's end-of-call signals.

    ``answered`` and ``duration_seconds`` are used only to *demote* an
    over-confident reason code, never to invent one: a reason that claims the
    recipient spoke, on a call the provider says was never answered, is
    downgraded rather than trusted.
    """
    code = _normalise(reason)
    state = _normalise(status)

    result: Optional[Classification] = None
    if code:
        result = _EXACT.get(code) or _match_pattern(code)
    if result is None and state:
        result = _EXACT.get(state) or _match_pattern(state)
    if result is None:
        result = UNCLASSIFIED if (code or state) else _c(
            CallOutcome.UNKNOWN,
            CallStatus.COMPLETED,
            "The call ended without a reported reason.",
            True,
        )

    # The provider explicitly says nothing was answered: a "customer spoke"
    # reading cannot be correct, whatever the reason code says.
    if answered is False and result.outcome in (
        CallOutcome.ANSWERED_HUMAN,
        CallOutcome.CONNECTED,
    ):
        return NO_ANSWER

    # A "connected" call with no measurable duration did not really connect.
    if (
        duration_seconds is not None
        and duration_seconds <= 0
        and result.outcome in (CallOutcome.ANSWERED_HUMAN, CallOutcome.CONNECTED)
    ):
        return NO_ANSWER

    return result


def describe(reason: Optional[str], **kwargs) -> str:
    """Operator-facing sentence for a provider reason code."""
    return classify(reason, **kwargs).label


def known_reason_codes() -> Iterable[str]:
    return tuple(_EXACT)


def _normalise(value: Optional[str]) -> str:
    return (value or "").strip().lower().replace(" ", "-")


def _match_pattern(code: str) -> Optional[Classification]:
    for pattern, classification in _PATTERNS:
        if pattern.search(code):
            return classification
    return None

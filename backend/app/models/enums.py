"""Domain enumerations.

Stored as VARCHAR with a CHECK constraint rather than a native PostgreSQL enum:
adding a value to a native enum requires a migration that cannot run inside a
transaction on older servers, which makes routine additions operationally risky.
"""
from __future__ import annotations

from enum import Enum


class StrEnum(str, Enum):
    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


class Role(StrEnum):
    AGENT = "agent"
    SUPERVISOR = "supervisor"
    ADMIN = "admin"

    @property
    def rank(self) -> int:
        return _ROLE_RANK[self]

    def satisfies(self, required: "Role") -> bool:
        return self.rank >= required.rank


_ROLE_RANK = {Role.AGENT: 10, Role.SUPERVISOR: 20, Role.ADMIN: 30}


class TenantStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class Provider(StrEnum):
    """Telephony / voice-AI providers the platform integrates."""

    VAPI = "vapi"
    SIGNALWIRE = "signalwire"
    TWILIO = "twilio"
    TELNYX = "telnyx"
    #: Australian carrier. Numbers and SIP transport only — it has no
    #: call-origination API, so it is never a voice engine.
    CRAZYTEL = "crazytel"


class NumberAssignment(StrEnum):
    """Who a phone number is for.

    ``AGENT`` — a person's device: their softphone rings on it and they dial
    from it. ``AI`` — the dialling pool for AI campaigns. An unassigned number
    is in the AI pool too (it is what a fresh purchase is), but an agent's
    number is never: a customer rung by the AI from the number they then call
    back to reach a person is exactly the confusion this distinction prevents.
    """

    AGENT = "agent"
    AI = "ai"


class NumberInboundPolicy(StrEnum):
    """What answers when someone rings one of our numbers.

    ``AI`` — the organisation's agent, in its voice, with its hand-off
    destinations; the call is recorded like any other. ``PERSON`` — the
    assigned user's device (or a SIP address), for numbers that exist to reach
    a human. ``NONE`` — not in service. Nobody sits in a browser waiting for
    the AI's numbers to ring: the agent is the default.
    """

    AI = "ai"
    PERSON = "person"
    NONE = "none"


class WebhookEvent(StrEnum):
    """What an organisation can be told about, as it happens.

    Named ``object.past_tense``: each is a fact that has already occurred, never
    a request. The catalogue is the enum — adding one here is what makes it
    exist for the picker, the emitter and the delivery log alike.
    """

    CALL_COMPLETED = "call.completed"
    CALL_HANDED_OFF = "call.handed_off"
    CAMPAIGN_STARTED = "campaign.started"
    CAMPAIGN_PAUSED = "campaign.paused"
    CAMPAIGN_COMPLETED = "campaign.completed"
    CONTACT_CREATED = "contact.created"
    CONTACTS_IMPORTED = "contacts.imported"
    NUMBER_ROTATED = "number.rotated"
    WALLET_LOW = "wallet.low"
    #: Sent on demand from Settings so an endpoint can be proven before any
    #: real event depends on it.
    WEBHOOK_TEST = "webhook.test"


class WebhookDeliveryStatus(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"


class AutomationAction(StrEnum):
    """What a rule may do. Each is something the product already does by hand;
    a rule just does it when an event says so. Nothing here reaches outside
    the organisation's own data, and nothing here raises another event — so a
    rule cannot trigger a rule, and there is no loop to guard against."""

    ADD_TO_CAMPAIGN = "add_to_campaign"
    SET_CONTACT_STATUS = "set_contact_status"
    ADD_TO_DO_NOT_CALL = "add_to_do_not_call"
    #: Deliver this event to the organisation's webhook even if it is not one
    #: of the events they subscribed to.
    SEND_WEBHOOK = "send_webhook"


class AutomationRunOutcome(StrEnum):
    #: The conditions did not hold for this event.
    SKIPPED = "skipped"
    APPLIED = "applied"
    #: The action could not be performed; the reason is on the run.
    FAILED = "failed"


class CampaignStatus(StrEnum):
    DRAFT = "draft"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class LeadStatus(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    DIALING = "dialing"
    COMPLETED = "completed"
    FAILED = "failed"
    SUPPRESSED = "suppressed"
    EXHAUSTED = "exhausted"
    CANCELLED = "cancelled"


#: Lead states the dialer may claim work from.
CLAIMABLE_LEAD_STATUSES = (LeadStatus.PENDING, LeadStatus.QUEUED)
#: Lead states that will never be dialled again.
TERMINAL_LEAD_STATUSES = (
    LeadStatus.COMPLETED,
    LeadStatus.SUPPRESSED,
    LeadStatus.EXHAUSTED,
    LeadStatus.CANCELLED,
)


class CallDirection(StrEnum):
    OUTBOUND = "outbound"
    INBOUND = "inbound"


class CallKind(StrEnum):
    """Who spoke for the organisation on the call."""

    #: The AI agent placed or answered it.
    AI = "ai"
    #: A person did, from their own device, with the platform bridging.
    HUMAN = "human"


class UserDevice(StrEnum):
    """How the platform reaches a staff member for a human call."""

    #: The softphone in this web application.
    BROWSER = "browser"
    #: Their own phone number — a mobile or a landline.
    PHONE = "phone"
    #: A SIP address — a desk phone or a PBX extension.
    SIP = "sip"


class CallStatus(StrEnum):
    QUEUED = "queued"
    RINGING = "ringing"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in (CallStatus.COMPLETED, CallStatus.FAILED, CallStatus.CANCELLED)


class CallOutcome(StrEnum):
    """Normalised commercial result of a call, derived from provider signals.

    This is the vocabulary the product reports in; provider-specific reason
    codes never reach the UI or the reputation engine directly.
    """

    ANSWERED_HUMAN = "answered_human"
    #: The call was answered, but the provider did not identify what answered
    #: it. Connected for answer-rate purposes; never reported as a human.
    CONNECTED = "connected"
    VOICEMAIL = "voicemail"
    NO_ANSWER = "no_answer"
    BUSY = "busy"
    REJECTED = "rejected"
    INVALID_NUMBER = "invalid_number"
    CARRIER_BLOCKED = "carrier_blocked"
    PROVIDER_ERROR = "provider_error"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"

    @property
    def is_connected(self) -> bool:
        """Did the call reach the destination at all?"""
        return self in (
            CallOutcome.ANSWERED_HUMAN,
            CallOutcome.CONNECTED,
            CallOutcome.VOICEMAIL,
        )

    @property
    def counts_toward_answer_rate(self) -> bool:
        """Outcomes that represent a delivered dial attempt.

        Provider errors and cancellations say nothing about how carriers or
        recipients treat the caller ID, so they are excluded from the
        denominator rather than silently depressing the score.
        """
        return self not in (
            CallOutcome.PROVIDER_ERROR,
            CallOutcome.CANCELLED,
            CallOutcome.UNKNOWN,
        )


class NumberStatus(StrEnum):
    ACTIVE = "active"
    RETIRED = "retired"
    RELEASED = "released"


class HealthStatus(StrEnum):
    HEALTHY = "healthy"
    WARNING = "warning"
    HIGH_RISK = "high_risk"
    FLAGGED = "flagged"
    RETIRED = "retired"
    UNKNOWN = "unknown"


class Attestation(StrEnum):
    """STIR/SHAKEN attestation level as reported by the carrier."""

    A = "A"
    B = "B"
    C = "C"
    UNKNOWN = "unknown"


class ReputationEventType(StrEnum):
    CALL_OUTCOME = "call_outcome"
    SPAM_COMPLAINT = "spam_complaint"
    CARRIER_BLOCK = "carrier_block"
    ATTESTATION_CHECK = "attestation_check"
    MANUAL_FLAG = "manual_flag"
    ROTATION = "rotation"


class TransactionType(StrEnum):
    TOPUP = "topup"
    USAGE = "usage"
    REFUND = "refund"
    ADJUSTMENT = "adjustment"


class TransactionStatus(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    REVERSED = "reversed"


class TransferType(StrEnum):
    BLIND = "blind"
    WARM = "warm"
    QUEUE = "queue"


class TransferStatus(StrEnum):
    INITIATED = "initiated"
    CONSULTING = "consulting"
    BRIDGED = "bridged"
    CANCELLED = "cancelled"
    FAILED = "failed"


class SupervisorMode(StrEnum):
    LISTEN = "listen"
    WHISPER = "whisper"
    BARGE = "barge"
    TAKEOVER = "takeover"


class SupervisorSessionStatus(StrEnum):
    REQUESTED = "requested"
    ACTIVE = "active"
    ENDED = "ended"
    FAILED = "failed"


class SuppressionReason(StrEnum):
    DO_NOT_CALL = "do_not_call"
    OPT_OUT = "opt_out"
    COMPLAINT = "complaint"
    INVALID = "invalid"
    MANUAL = "manual"

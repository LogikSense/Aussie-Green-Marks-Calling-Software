"""Request and response models for the v1 API.

Kept in one module because these shapes are read together: a reviewer checking
that credentials are masked, or that a contact response carries no SSN, should
not have to open eight files to be sure.

Two rules run through all of it:

* **Nothing sensitive is echoed.** Provider credentials are write-only and come
  back masked. The previous ``GET /settings`` returned every API key in full to
  the browser.
* **Derived values are derived.** Campaign progress and number health are read
  from services at request time rather than from stored columns that drift.
"""
from __future__ import annotations

import ipaddress
import re
from datetime import datetime, time
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Optional

from pydantic import Field, field_validator, model_validator

from app.core.config import settings

from app.models.enums import (
    Attestation,
    AutomationAction,
    AutomationRunOutcome,
    CallDirection,
    CallKind,
    CallOutcome,
    CallStatus,
    CampaignStatus,
    HealthStatus,
    LeadStatus,
    NumberAssignment,
    NumberInboundPolicy,
    NumberStatus,
    Provider,
    Role,
    SupervisorMode,
    SuppressionReason,
    TransactionStatus,
    TransactionType,
    UserDevice,
    WebhookDeliveryStatus,
    WebhookEvent,
)
from app.core.phone import normalise_phone
from app.schemas.common import Schema

#: Voice and model identifiers, and the language tags that travel with them.
#: Defined here because the API is the boundary where a bad value should be
#: refused, before it reaches a provider adapter.
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$")
#: ``sip:user@host[:port]`` and nothing else. The user part is what a PBX
#: routes on (an extension, a queue name); the host is a name or an address.
_SIP_URI = re.compile(
    r"^(?P<scheme>sips?):(?P<user>[A-Za-z0-9._+~*'()-]{1,64})@"
    r"(?P<host>(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
    r"|\d{1,3}(?:\.\d{1,3}){3})(?::(?P<port>\d{1,5}))?$",
    re.IGNORECASE,
)


def validate_sip_uri(value: str) -> str:
    """Accept a plain SIP address a cloud voice engine can actually reach.

    Rejects parameters and headers (``;transport=``, ``?X-Header=``): they are
    valid SIP, but a hand-off target is chosen by an operator and read by a
    model, and neither should be able to smuggle signalling to the far end.
    Rejects private and loopback addresses outright — the engines placing
    these calls live on the public internet, so such a target can never
    connect, and saying so now beats a campaign that fails on every hand-off.
    """
    match = _SIP_URI.match(value.strip())
    if match is None:
        raise ValueError(
            "A SIP target must look like sip:2001@pbx.example.com — no spaces, "
            "parameters or headers."
        )
    host, port = match.group("host"), match.group("port")
    if port is not None and not 1 <= int(port) <= 65535:
        raise ValueError("The SIP port must be between 1 and 65535.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and (
        address.is_private or address.is_loopback or address.is_link_local
        or address.is_reserved or address.is_multicast
    ):
        raise ValueError(
            f"{host} is a private address. The voice engine dials from the public "
            "internet, so the PBX must be reachable by a public name or address."
        )
    return f"{match.group('scheme').lower()}:{match.group('user')}@{host.lower()}" + (
        f":{port}" if port else ""
    )

# =============================================================== auth
class RegisterRequest(Schema):
    email: Annotated[str, Field(max_length=255)]
    password: Annotated[str, Field(min_length=10, max_length=256)]
    full_name: Optional[Annotated[str, Field(max_length=255)]] = None
    organisation_name: Optional[Annotated[str, Field(max_length=255)]] = None


class LoginRequest(Schema):
    email: Annotated[str, Field(max_length=255)]
    password: Annotated[str, Field(max_length=256)]


class RefreshRequest(Schema):
    refresh_token: Annotated[str, Field(max_length=512)]


class ChangePasswordRequest(Schema):
    current_password: Annotated[str, Field(max_length=256)]
    new_password: Annotated[str, Field(min_length=10, max_length=256)]


class ForgotPasswordRequest(Schema):
    email: Annotated[str, Field(max_length=255)]


class ResetPasswordRequest(Schema):
    token: Annotated[str, Field(max_length=512)]
    new_password: Annotated[str, Field(min_length=10, max_length=256)]


class InviteUserRequest(Schema):
    email: Annotated[str, Field(max_length=255)]
    password: Annotated[str, Field(min_length=10, max_length=256)]
    full_name: Optional[Annotated[str, Field(max_length=255)]] = None
    role: Role = Role.AGENT


class UserOut(Schema):
    id: int
    email: str
    full_name: Optional[str]
    role: Role
    tenant_id: int
    is_active: bool
    last_login_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    #: How this person is reached for a human call. Their own phone number and
    #: SIP address are returned only to themselves (see ``/auth/me``); a
    #: colleague listing sees the device kind alone.
    device: UserDevice = UserDevice.BROWSER


class MeOut(UserOut):
    phone_e164: Optional[str] = None
    sip_uri: Optional[str] = None


class ProfileUpdate(Schema):
    """What a person may change about themselves: their name and their device."""

    full_name: Optional[Annotated[str, Field(max_length=255)]] = None
    device: Optional[UserDevice] = None
    #: Their own phone, in any spelling; parsed against ``phone_country``.
    phone: Optional[Annotated[str, Field(max_length=64)]] = None
    phone_country: Optional[Annotated[str, Field(min_length=2, max_length=2)]] = None
    sip_uri: Optional[Annotated[str, Field(max_length=255)]] = None


class TenantOut(Schema):
    id: int
    name: str
    slug: str


class SessionOut(Schema):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserOut


# =============================================================== contacts
class ContactOut(Schema):
    id: int
    external_id: str
    first_name: str
    last_name: str
    phone_e164: Optional[str]
    phone_raw: str
    phone_country: Optional[str]
    phone_type: Optional[str]
    email: Optional[str]
    timezone: Optional[str]
    status: str
    source: str
    last_contacted_at: Optional[datetime]
    created_at: Optional[datetime] = None

    #: Why this contact cannot be dialled, when that is the case. Surfaced so an
    #: operator can fix the row rather than wonder why it is never called.
    unreachable_reason: Optional[str] = None


class ContactDetailOut(ContactOut):
    address: Optional[str] = None
    #: Free-form imported fields. Excluded from list responses because a legacy
    #: import may have carried identity-verification data into it.
    attributes: Optional[dict[str, Any]] = None


class ContactCreateRequest(Schema):
    external_id: Optional[Annotated[str, Field(max_length=255)]] = None
    first_name: Annotated[str, Field(min_length=1, max_length=255)]
    last_name: Annotated[str, Field(max_length=255)] = ""
    phone: Annotated[str, Field(max_length=64)]
    country: Optional[Annotated[str, Field(min_length=2, max_length=2)]] = None
    email: Optional[Annotated[str, Field(max_length=255)]] = None
    timezone: Optional[Annotated[str, Field(max_length=64)]] = None


class NoteOut(Schema):
    id: int
    body: str
    author_user_id: Optional[int]
    #: Resolved at read time; a note outlives a deactivated author.
    author_name: Optional[str] = None
    created_at: Optional[datetime] = None


class NoteCreateRequest(Schema):
    body: Annotated[str, Field(min_length=1, max_length=5000)]

    @field_validator("body")
    @classmethod
    def _trimmed(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A note needs some text.")
        return value


class ContactHistoryItemOut(Schema):
    """One thing that happened with a contact, whatever kind of thing.

    A single flat shape rather than one class per kind: the timeline renders
    them in one list, ordered by ``at``, and the optional fields are exactly
    those the kind carries. ``kind`` is what the interface switches on.
    """

    kind: str  # "call" | "handoff" | "note"
    at: datetime
    # call
    call_id: Optional[int] = None
    direction: Optional[CallDirection] = None
    outcome: Optional[CallOutcome] = None
    outcome_label: Optional[str] = None
    status: Optional[CallStatus] = None
    duration_seconds: Optional[int] = None
    has_recording: bool = False
    has_transcript: bool = False
    summary: Optional[str] = None
    # handoff
    transfer_type: Optional[str] = None
    transfer_target: Optional[str] = None
    transfer_by_agent: bool = False
    # note
    note_id: Optional[int] = None
    body: Optional[str] = None
    author_name: Optional[str] = None


class ContactUpdateRequest(Schema):
    """Change a contact. Every field optional; omitted fields are untouched.

    A phone change is re-parsed against the given (or organisation) region
    exactly as on create, so an edited number is as validated as a new one.
    ``external_id`` is not editable: it is the key an import matches on, and
    changing it would make the next import create a duplicate.
    """

    first_name: Optional[Annotated[str, Field(min_length=1, max_length=255)]] = None
    last_name: Optional[Annotated[str, Field(max_length=255)]] = None
    phone: Optional[Annotated[str, Field(min_length=1, max_length=64)]] = None
    country: Optional[Annotated[str, Field(min_length=2, max_length=2)]] = None
    email: Optional[Annotated[str, Field(max_length=255)]] = None
    address: Optional[Annotated[str, Field(max_length=1000)]] = None
    timezone: Optional[Annotated[str, Field(max_length=64)]] = None
    status: Optional[Annotated[str, Field(min_length=1, max_length=64)]] = None

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value.strip())
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"{value} is not a recognised timezone.")
        return value.strip()


class ImportProblem(Schema):
    row: int
    external_id: Optional[str]
    error: Optional[str]


class ImportReportOut(Schema):
    imported: int
    updated: int
    skipped: int
    unreachable: int
    total: int
    problems: list[ImportProblem]
    problems_truncated: int


class SuppressionOut(Schema):
    id: int
    phone_e164: str
    reason: SuppressionReason
    note: Optional[str]
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None


class SuppressionCreateRequest(Schema):
    phone: Annotated[str, Field(max_length=64)]
    reason: SuppressionReason = SuppressionReason.MANUAL
    note: Optional[Annotated[str, Field(max_length=255)]] = None


def _at_least_one_day(value: Optional[list[int]]) -> Optional[list[int]]:
    """Reject a campaign that may dial on no day at all.

    Shared by create and update so the two cannot drift: an empty list is a
    campaign that can never run, and the dialer must never have to guess
    whether that was meant.
    """
    if value is None:
        return None
    if not value:
        raise ValueError("Choose at least one day on which calls may be made.")
    return sorted(set(value))


class HandoffDestination(Schema):
    """A person, extension or queue the agent may hand a call to.

    The target is a SIP URI — how a PBX extension or queue is addressed — or an
    E.164 number. Only the plain ``sip:user@host`` form is accepted: URI
    parameters and embedded headers are legitimate SIP, but here they would let
    a destination carry instructions to the far end that nobody reviewed, and
    no PBX hand-off needs them.
    """

    label: Annotated[str, Field(min_length=1, max_length=64)]
    target: Annotated[str, Field(min_length=4, max_length=255)]
    #: Read by the agent to decide when to hand off. Written for the model.
    description: Annotated[str, Field(min_length=8, max_length=500)]
    warm: bool = False
    message: Optional[Annotated[str, Field(max_length=300)]] = None

    @field_validator("target")
    @classmethod
    def _sip_or_number(cls, value: str) -> str:
        candidate = value.strip()
        if candidate.lower().startswith(("sip:", "sips:")):
            return validate_sip_uri(candidate)
        parsed = normalise_phone(candidate)
        if not parsed.is_valid or not parsed.e164:
            raise ValueError(
                "A hand-off target must be a SIP URI such as sip:2001@pbx.example.com "
                "or a valid phone number."
            )
        return parsed.e164

    @field_validator("label", "description", "message")
    @classmethod
    def _trimmed(cls, value: Optional[str]) -> Optional[str]:
        return value.strip() if isinstance(value, str) else value


class HandoffSettings(Schema):
    """Where an agent may hand calls to a person.

    One definition serves the organisation default and every campaign, so the
    fallback between them is a plain ``or``. Labels are unique within a set
    because the engine exposes them to the model as the names it chooses by.
    """

    destinations: Annotated[list[HandoffDestination], Field(min_length=1, max_length=8)]

    @field_validator("destinations")
    @classmethod
    def _distinct_labels(cls, value: list[HandoffDestination]) -> list[HandoffDestination]:
        seen: set[str] = set()
        for destination in value:
            key = destination.label.lower()
            if key in seen:
                raise ValueError(f"Two hand-off destinations are both called {destination.label!r}.")
            seen.add(key)
        return value


# =============================================================== voices
class VoiceSettings(Schema):
    """An ElevenLabs voice choice, with the tuning the engine should apply.

    One definition serves the organisation default and every campaign, so the
    two can never drift apart and the fallback between them is a plain
    ``or``. Ranges are ElevenLabs' own: the four tuning values are fractions,
    and a value outside them is rejected here rather than by the engine
    mid-call.
    """

    voice_id: Annotated[str, Field(min_length=1, max_length=128)]
    #: ElevenLabs TTS model. Omitted leaves the engine's default.
    model: Optional[Annotated[str, Field(max_length=128)]] = None
    #: BCP-47 tag the agent speaks. Required by SignalWire, inferred by Vapi.
    language: Optional[Annotated[str, Field(max_length=32)]] = None
    stability: Optional[Annotated[float, Field(ge=0.0, le=1.0)]] = None
    similarity_boost: Optional[Annotated[float, Field(ge=0.0, le=1.0)]] = None
    style: Optional[Annotated[float, Field(ge=0.0, le=1.0)]] = None
    speaker_boost: Optional[bool] = None

    @field_validator("voice_id", "model")
    @classmethod
    def _identifier_shape(cls, value: Optional[str]) -> Optional[str]:
        # SignalWire composes these into one "elevenlabs.<voice>:<model>"
        # string, so a value containing "." or ":" would silently select a
        # different engine or model.
        if value is None:
            return None
        candidate = value.strip()
        if candidate and not _IDENTIFIER.match(candidate):
            raise ValueError(
                "A voice or model identifier may contain only letters, "
                "numbers, - and _."
            )
        return candidate or None

    @field_validator("language")
    @classmethod
    def _language_shape(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        candidate = value.strip()
        if candidate and not _LANGUAGE_TAG.match(candidate):
            raise ValueError(f"{candidate} is not a valid language tag.")
        return candidate or None


# ============================================================ call processes
class CaptureFieldType(str, Enum):
    """What kind of answer the agent captures for a field."""

    TEXT = "text"
    NUMBER = "number"
    YES_NO = "yes_no"
    DATE = "date"
    CHOICE = "choice"


#: Keys are what rules, webhooks and exports address an answer by, so they are
#: plain identifiers. ``summary`` is taken by the call summary itself.
_CAPTURE_KEY = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_RESERVED_CAPTURE_KEYS = frozenset({"summary"})


class CaptureField(Schema):
    """One answer the agent must capture on every call of a process."""

    key: Annotated[str, Field(min_length=1, max_length=40)]
    label: Annotated[str, Field(min_length=1, max_length=80)]
    type: CaptureFieldType = CaptureFieldType.TEXT
    #: The allowed answers, for a choice.
    options: list[Annotated[str, Field(min_length=1, max_length=60)]] = Field(default_factory=list, max_length=20)
    #: Read by the agent: what this answer means and how to get it.
    description: Optional[Annotated[str, Field(max_length=settings.capture_guidance_limit)]] = None

    @field_validator("key")
    @classmethod
    def _key_shape(cls, value: str) -> str:
        candidate = value.strip().lower()
        if not _CAPTURE_KEY.match(candidate):
            raise ValueError(
                "A field key starts with a letter and uses only lowercase letters, numbers and _."
            )
        if candidate in _RESERVED_CAPTURE_KEYS:
            raise ValueError(f"'{candidate}' is reserved. Choose another key.")
        return candidate

    @model_validator(mode="after")
    def _options_fit_type(self) -> "CaptureField":
        if self.type is CaptureFieldType.CHOICE and len(self.options) < 2:
            raise ValueError(f"'{self.label}' is a choice, so it needs at least two options.")
        if self.type is not CaptureFieldType.CHOICE and self.options:
            self.options = []
        return self


class CallProcessIn(Schema):
    """A call process as the organisation writes it."""

    name: Annotated[str, Field(min_length=1, max_length=120)]
    purpose: Optional[Annotated[str, Field(max_length=2000)]] = None
    script: Annotated[str, Field(min_length=20, max_length=40000)]
    first_message: Optional[Annotated[str, Field(max_length=1000)]] = None
    voice_settings: Optional[VoiceSettings] = None
    handoff_settings: Optional[HandoffSettings] = None
    capture_fields: list[CaptureField] = Field(
        default_factory=list, max_length=settings.capture_field_limit
    )

    @field_validator("capture_fields")
    @classmethod
    def _distinct_keys(cls, value: list[CaptureField]) -> list[CaptureField]:
        seen: set[str] = set()
        for item in value:
            if item.key in seen:
                raise ValueError(f"Two fields share the key '{item.key}'. Each needs its own.")
            seen.add(item.key)
        return value


class CallProcessOut(CallProcessIn):
    id: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    #: ``synced`` · ``not_synced`` (never sent, or Vapi not connected) ·
    #: ``error`` (the last sync failed; see ``vapi_sync_error``) ·
    #: ``changed_in_vapi`` (edited inside Vapi since the last sync).
    vapi_status: str = "not_synced"
    vapi_sync_error: Optional[str] = None
    #: Where it is used, so a change or a delete is made knowingly.
    campaign_count: int = 0
    number_count: int = 0
    is_default: bool = False


class ProcessVariableOut(Schema):
    """A placeholder a script may use, written ``{{name}}``."""

    name: str
    description: str


class VoiceOut(Schema):
    """One selectable voice, as the picker shows it."""

    voice_id: str
    name: str
    category: str
    description: Optional[str] = None
    #: Sample audio hosted by ElevenLabs, for the preview button.
    preview_url: Optional[str] = None
    labels: dict[str, str] = Field(default_factory=dict)
    languages: list[str] = Field(default_factory=list)
    #: False for a voice belonging to this organisation's own library. Those
    #: play on Vapi but not on SignalWire, so the picker can say why.
    stock: bool = True


class VoicePageOut(Schema):
    voices: list[VoiceOut]
    #: Opaque cursor for the next page; null when this is the last one.
    next_page_token: Optional[str] = None
    has_more: bool = False
    total_count: Optional[int] = None
    #: True when the engine this catalogue was requested for can speak voices
    #: from the organisation's own library, not only ElevenLabs' stock ones.
    supports_custom_voices: bool = True
    #: Whose key answered. "tenant" means failures are theirs to fix.
    credential_owner: str = "platform"


class VoiceLanguageOut(Schema):
    code: str
    name: str


class EngineCapabilitiesOut(Schema):
    """What a voice engine can be asked to do, read from its adapter.

    Published so the interface can disable a control — with the reason — for an
    engine that cannot honour it, instead of allowing it and having the server
    refuse the save.
    """

    provider: Provider
    supports_custom_voices: bool
    supports_warm_handoff: bool


class VoiceModelOut(Schema):
    model_id: str
    name: str
    description: Optional[str] = None
    #: Which tuning controls the picker should offer: ElevenLabs states these
    #: per model, so the form follows the model rather than guessing.
    can_use_style: bool = False
    can_use_speaker_boost: bool = False
    languages: list[VoiceLanguageOut] = Field(default_factory=list)


# =============================================================== campaigns
class CampaignCreateRequest(Schema):
    name: Annotated[str, Field(min_length=1, max_length=255)]
    description: Optional[Annotated[str, Field(max_length=2000)]] = None
    provider: Provider
    process_id: Optional[int] = None
    voice_agent_id: Optional[Annotated[str, Field(max_length=255)]] = None
    agent_prompt: Optional[Annotated[str, Field(max_length=20000)]] = None
    #: Omitted falls back to the organisation's default voice.
    voice_settings: Optional[VoiceSettings] = None
    #: Where the agent may hand the call to a person. Omitted falls back to the
    #: organisation default; no default means the agent cannot hand off.
    handoff_settings: Optional[HandoffSettings] = None

    max_concurrent_calls: Annotated[int, Field(ge=1, le=200)] = 5
    calls_per_minute: Annotated[int, Field(ge=1, le=600)] = 20
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    retry_backoff_minutes: Annotated[int, Field(ge=5, le=1440)] = 60

    calling_window_start: time = time(9, 0)
    calling_window_end: time = time(20, 0)
    calling_days: list[Annotated[int, Field(ge=1, le=7)]] = Field(
        default_factory=lambda: [1, 2, 3, 4, 5]
    )
    default_timezone: Annotated[str, Field(max_length=64)] = "UTC"

    @field_validator("default_timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"{value} is not a recognised timezone.")
        return value

    _normalise_days = field_validator("calling_days")(_at_least_one_day)


class CampaignUpdateRequest(Schema):
    name: Optional[Annotated[str, Field(min_length=1, max_length=255)]] = None
    #: Who the campaign's calls are billed to. Admin-only, and required before
    #: a campaign can run — campaigns migrated from the old schema have none,
    #: because it had no such column.
    created_by_user_id: Optional[int] = None
    description: Optional[Annotated[str, Field(max_length=2000)]] = None
    process_id: Optional[int] = None
    voice_agent_id: Optional[Annotated[str, Field(max_length=255)]] = None
    agent_prompt: Optional[Annotated[str, Field(max_length=20000)]] = None
    #: Send null to clear the campaign's own voice and fall back to the
    #: organisation default; omit to leave it as it is.
    voice_settings: Optional[VoiceSettings] = None
    #: Same null-clears / omit-keeps rule as voice_settings.
    handoff_settings: Optional[HandoffSettings] = None
    max_concurrent_calls: Optional[Annotated[int, Field(ge=1, le=200)]] = None
    calls_per_minute: Optional[Annotated[int, Field(ge=1, le=600)]] = None
    max_attempts: Optional[Annotated[int, Field(ge=1, le=10)]] = None
    retry_backoff_minutes: Optional[Annotated[int, Field(ge=5, le=1440)]] = None
    calling_window_start: Optional[time] = None
    calling_window_end: Optional[time] = None
    calling_days: Optional[list[Annotated[int, Field(ge=1, le=7)]]] = None
    default_timezone: Optional[Annotated[str, Field(max_length=64)]] = None

    # Same rule as on create. Without it, PATCHing an empty list stored "no
    # days", which the dialer then read as "unset" and dialled Monday to
    # Friday — a campaign switched off in the interface that kept calling.
    _normalise_days = field_validator("calling_days")(_at_least_one_day)


class CampaignProgressOut(Schema):
    total_leads: int
    leads_by_status: dict[str, int]
    leads_remaining: int
    calls_made: int
    connected_calls: int
    connect_rate: Optional[float]
    talk_seconds: int
    progress: float


class CampaignOut(Schema):
    id: int
    name: str
    description: Optional[str]
    status: CampaignStatus
    #: Null means the campaign cannot run until an owner is set.
    created_by_user_id: Optional[int] = None
    provider: Provider
    #: The call process the campaign runs. Null for a campaign configured
    #: field by field before processes existed.
    process_id: Optional[int] = None
    voice_agent_id: Optional[str]
    agent_prompt: Optional[str]
    #: Null means this campaign speaks with the organisation's default voice.
    voice_settings: Optional[VoiceSettings] = None
    #: Null means the organisation default applies, if there is one.
    handoff_settings: Optional[HandoffSettings] = None
    max_concurrent_calls: int
    calls_per_minute: int
    max_attempts: int
    retry_backoff_minutes: int
    calling_window_start: time
    calling_window_end: time
    calling_days: Optional[list[int]]
    default_timezone: str
    created_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    progress: Optional[CampaignProgressOut] = None


class AddLeadsRequest(Schema):
    contact_ids: Optional[list[int]] = None
    #: When true, every dialable contact not already in the campaign is added.
    all_contacts: bool = False


class AddLeadsResult(Schema):
    added: int
    already_present: int
    skipped_unreachable: int


class LeadOut(Schema):
    id: int
    contact_id: int = Field(alias="customer_id")
    status: LeadStatus
    attempt_count: int
    next_attempt_at: Optional[datetime]
    last_attempt_at: Optional[datetime]
    last_outcome: Optional[CallOutcome]
    status_reason: Optional[str]


# =============================================================== calls
class CallOut(Schema):
    id: int
    provider: Provider
    provider_call_id: Optional[str]
    direction: CallDirection
    #: Whether the AI or a person spoke for the organisation.
    kind: CallKind = CallKind.AI
    campaign_id: Optional[int]
    contact_id: Optional[int] = Field(alias="customer_id")
    from_number: Optional[str]
    to_number: str
    status: CallStatus
    outcome: Optional[CallOutcome]
    #: Plain-language outcome. The raw provider reason code is never surfaced.
    outcome_label: Optional[str] = None
    started_at: Optional[datetime]
    answered_at: Optional[datetime]
    ended_at: Optional[datetime]
    duration_seconds: Optional[int]
    cost_credits: Optional[Decimal]
    sentiment_score: Optional[float] = None
    sentiment_label: Optional[str] = None
    #: The process the call ran and what the agent captured for its fields.
    process_id: Optional[int] = None
    answers: Optional[dict[str, Any]] = None
    created_at: Optional[datetime] = None


class CallDetailOut(CallOut):
    recording_url: Optional[str] = None
    transcript: Optional[str] = None
    summary: Optional[str] = None


class HumanCallRequest(Schema):
    """A call the signed-in person makes themselves, from their device."""

    phone: Optional[Annotated[str, Field(max_length=64)]] = None
    country: Optional[Annotated[str, Field(min_length=2, max_length=2)]] = None
    contact_id: Optional[int] = None
    #: A specific number to call from; otherwise the platform chooses.
    caller_id_number_id: Optional[int] = None
    #: Where to ring the person for this call; otherwise their saved default.
    device: Optional[UserDevice] = None

    @model_validator(mode="after")
    def _someone_to_call(self) -> "HumanCallRequest":
        if not (self.phone or "").strip() and self.contact_id is None:
            raise ValueError("Give a phone number or choose a contact.")
        return self


class ManualCallRequest(Schema):
    phone: Annotated[str, Field(max_length=64)]
    country: Optional[Annotated[str, Field(min_length=2, max_length=2)]] = None
    first_name: Optional[Annotated[str, Field(max_length=255)]] = None
    last_name: Optional[Annotated[str, Field(max_length=255)]] = None
    contact_id: Optional[int] = None
    provider: Optional[Provider] = None
    #: The process to run; omitted uses the organisation's default process.
    process_id: Optional[int] = None
    agent_prompt: Optional[Annotated[str, Field(max_length=20000)]] = None
    voice_agent_id: Optional[Annotated[str, Field(max_length=255)]] = None


# =============================================================== numbers
class NumberHealthOut(Schema):
    score: Optional[int]
    status: HealthStatus
    answer_rate: Optional[float]
    scored_attempts: int
    spam_complaints: int
    carrier_blocks: int
    attestation: Attestation
    attestation_checked_at: Optional[datetime]
    #: Sentences explaining the score, or why there is not one yet.
    reasons: list[str] = Field(default_factory=list)


class NumberOut(Schema):
    id: int
    phone_number: str
    provider: Provider
    friendly_name: Optional[str]
    locality: Optional[str]
    region: Optional[str]
    country: Optional[str]
    status: NumberStatus
    is_spare: bool
    assigned_to_user_id: Optional[int]
    #: "agent" (a person's device), "ai" (the campaign dialling pool), or null
    #: (unassigned — also dialled by campaigns).
    assignment_type: Optional[NumberAssignment]
    last_rotated_at: Optional[datetime]
    created_at: Optional[datetime] = None
    health: Optional[NumberHealthOut] = None
    #: Set once the voice engine has been taught to dial through this number's
    #: carrier trunk. Until then a number from a transport-only carrier is in
    #: the inventory but cannot be called from, and the interface says so.
    bridged: bool = False
    #: Why the number is not yet connected to the voice engine, when the
    #: purchase succeeded but the connection step did not. The number is
    #: bought and recorded; "Connect" retries the step.
    connection_issue: Optional[str] = None
    #: What answers when this number is rung.
    inbound_policy: NumberInboundPolicy = NumberInboundPolicy.AI
    #: The process the AI runs when it answers. Null uses the default process.
    process_id: Optional[int] = None


class InboundPolicyRequest(Schema):
    policy: NumberInboundPolicy
    #: For the AI policy: the process it runs. Null uses the default process.
    process_id: Optional[int] = None


class AvailableNumberOut(Schema):
    phone_number: str
    friendly_name: str
    locality: Optional[str]
    region: Optional[str]
    country: Optional[str]
    monthly_cost: Optional[float]
    #: Carrier-specific facts — number type, setup fee, channel count. Passed
    #: through rather than flattened into columns of ours, because what a
    #: carrier reports differs and inventing a common shape would drop the
    #: parts that matter for choosing (an AU mobile versus a landline).
    capabilities: dict[str, Any] = Field(default_factory=dict)


class CarrierCapabilitiesOut(Schema):
    """What a carrier can be asked, so the interface offers only that."""

    provider: Provider
    #: NumberSearch fields this carrier honours; the rest are not rendered.
    search_filters: list[str]
    #: True when a service address and account holder must exist first.
    requires_registration: bool
    #: True when the organisation has already provided them.
    registered: bool
    #: True when numbers from this carrier need a trunk before they can dial.
    requires_bridge: bool
    #: True when this carrier can run the AI agent on an inbound call itself.
    hosts_inbound_agent: bool = False
    #: Categories this carrier sells, in its own vocabulary. Empty when it does
    #: not categorise inventory, in which case no type control is offered.
    number_types: list[str] = Field(default_factory=list)


class CarrierRegistrationOut(Schema):
    """The address and account holder numbers are registered against.

    Identifiers only. The personal data itself stays at the carrier, which is
    where the regulator expects it to be held.
    """

    address_id: Optional[str] = None
    person_id: Optional[str] = None
    #: What the carrier has on file, for confirming the right one is selected.
    addresses: list[dict[str, Any]] = Field(default_factory=list)
    owners: list[dict[str, Any]] = Field(default_factory=list)


class CarrierAddressRequest(Schema):
    """An Australian service address, in the carrier's own G-NAF shape.

    Deliberately not remodelled into a tidy street/number pair: this is the
    address given to emergency services, and the carrier's field set is the one
    the regulator's data matches against. Optional parts are passed through
    untouched rather than guessed at.
    """

    city: Annotated[str, Field(min_length=1, max_length=128)]
    state: Annotated[str, Field(min_length=2, max_length=8)]
    postcode: Annotated[str, Field(pattern=r"^\d{4}$")]
    street_name: Optional[Annotated[str, Field(max_length=128)]] = None
    street_type: Optional[Annotated[str, Field(max_length=32)]] = None
    street_number_first: Optional[Annotated[str, Field(max_length=16)]] = None
    unit_type: Optional[Annotated[str, Field(max_length=32)]] = None
    unit_number: Optional[Annotated[str, Field(max_length=16)]] = None
    building_name: Optional[Annotated[str, Field(max_length=128)]] = None
    nickname: Optional[Annotated[str, Field(max_length=128)]] = None


class CarrierPersonRequest(Schema):
    """The account holder a number is registered to."""

    name_1: Annotated[str, Field(min_length=1, max_length=128)]
    name_2: Annotated[str, Field(min_length=1, max_length=128)]
    title: Annotated[str, Field(min_length=1, max_length=32)]
    #: R residential, B business, G government, C charity, N not-for-profit.
    person_type: Annotated[str, Field(pattern=r"^[RBGCN]$")]
    contact_number: Annotated[str, Field(min_length=1, max_length=32)]
    nickname: Annotated[str, Field(min_length=1, max_length=128)]
    contact_name_1: Annotated[str, Field(min_length=1, max_length=128)]
    contact_name_2: Annotated[str, Field(min_length=1, max_length=128)]
    birthdate: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]


class CarrierRegistrationSelect(Schema):
    """Choose which registered address and holder new numbers are bought against.

    Either can be chosen on its own; an operator picks the address first and
    the holder second, and requiring both in one request made the first
    choice fail. Registration is complete once both are set.
    """

    address_id: Optional[Annotated[str, Field(min_length=1, max_length=64)]] = None
    person_id: Optional[Annotated[str, Field(min_length=1, max_length=64)]] = None

    @model_validator(mode="after")
    def _something_chosen(self) -> "CarrierRegistrationSelect":
        if self.address_id is None and self.person_id is None:
            raise ValueError("Choose an address or an account holder.")
        return self


class PurchaseNumberRequest(Schema):
    provider: Provider
    phone_number: Annotated[str, Field(max_length=32)]
    assign_to_user_id: Optional[int] = None


class AssignNumberRequest(Schema):
    """Give a number to a person, to the AI dialling pool, or to nobody.

    A ``user_id`` means a person. ``assignment: "ai"`` with no user means the
    AI pool. Neither means unassigned. A user *and* "ai" is contradictory and
    refused rather than guessed at.
    """

    user_id: Optional[int] = None
    assignment: Optional[NumberAssignment] = None

    @model_validator(mode="after")
    def _coherent(self) -> "AssignNumberRequest":
        if self.user_id is not None and self.assignment is NumberAssignment.AI:
            raise ValueError("A number is assigned to a person or to AI agents, not both.")
        if self.user_id is not None:
            self.assignment = NumberAssignment.AGENT
        return self


class RotationResultOut(Schema):
    rotated: bool
    reason: str
    retired_number: Optional[str] = None
    replacement_number: Optional[str] = None
    score: Optional[int] = None


class ComplaintRequest(Schema):
    note: Optional[Annotated[str, Field(max_length=255)]] = None


# =============================================================== billing
class WalletOut(Schema):
    balance: Decimal
    currency: str
    #: What one minute of connected calling costs, so the UI stops hardcoding
    #: "$0.50 / call" while the server reads a configured rate.
    price_per_minute: Decimal
    estimated_minutes_remaining: Optional[int] = None


class TransactionOut(Schema):
    id: int
    amount: Decimal
    balance_after: Optional[Decimal]
    type: TransactionType
    status: TransactionStatus
    description: Optional[str]
    reference: str
    call_id: Optional[int]
    created_at: Optional[datetime] = None


# =============================================================== settings
class TenantSettingsOut(Schema):
    """Credentials come back masked and are never returned in full."""

    voice_ai_provider: str
    ai_agent_prompt: str
    vapi_assistant_id: str
    vapi_phone_number_id: str
    crm_endpoint: str
    webhook_url: str
    chatwoot_url: str
    chatwoot_account_id: str
    auto_rotation_enabled: bool
    min_health_threshold: int
    #: The organisation-wide default voice, used by any campaign that does not
    #: choose its own.
    voice_settings: Optional[VoiceSettings] = None
    #: The organisation-wide hand-off destinations, likewise.
    handoff_settings: Optional[HandoffSettings] = None
    #: Events the organisation's webhook receives. Null means every event.
    webhook_events: Optional[list[WebhookEvent]] = None
    #: True once a webhook secret is stored; the value itself is never returned.
    webhook_secret_set: bool = False
    low_balance_threshold: Decimal = Decimal("0")
    #: The process used wherever none is chosen.
    default_process_id: Optional[int] = None

    vapi_api_key_masked: str = ""
    crm_api_key_masked: str = ""
    chatwoot_access_token_masked: str = ""
    #: True once Chatwoot's webhook secret is stored; the value is never returned.
    chatwoot_webhook_secret_set: bool = False
    #: The address to register as a webhook in Chatwoot. Empty until the
    #: deployment has a public HTTPS origin.
    chatwoot_webhook_url: str = ""
    elevenlabs_api_key_masked: str = ""
    crazytel_api_key_masked: str = ""
    #: True when a voice catalogue can be listed at all — with this
    #: organisation's own key or the platform's.
    voice_catalogue_available: bool = False
    #: How many answers a call process may collect, and how long one answer's
    #: guidance may be. The editor reads these rather than keeping its own copy.
    capture_field_limit: int = 60
    capture_guidance_limit: int = 2000
    #: True once a service address and account holder are registered, which
    #: Australian numbers cannot be bought without.
    carrier_registered: bool = False

    #: Which providers this deployment can actually offer, so the UI does not
    #: present a tab that can only ever return a configuration error.
    available_voice_providers: list[Provider] = Field(default_factory=list)
    available_number_providers: list[Provider] = Field(default_factory=list)
    #: True when provider callbacks can reach this deployment. When false,
    #: transcripts and call outcomes will not arrive on their own.
    webhooks_reachable: bool = False


class TenantSettingsUpdate(Schema):
    voice_ai_provider: Optional[Provider] = None
    ai_agent_prompt: Optional[Annotated[str, Field(max_length=20000)]] = None
    vapi_assistant_id: Optional[Annotated[str, Field(max_length=255)]] = None
    vapi_phone_number_id: Optional[Annotated[str, Field(max_length=255)]] = None
    crm_endpoint: Optional[Annotated[str, Field(max_length=512)]] = None
    webhook_url: Optional[Annotated[str, Field(max_length=512)]] = None
    chatwoot_url: Optional[Annotated[str, Field(max_length=512)]] = None
    chatwoot_account_id: Optional[Annotated[str, Field(max_length=100)]] = None
    auto_rotation_enabled: Optional[bool] = None
    min_health_threshold: Optional[Annotated[int, Field(ge=0, le=100)]] = None
    #: Send null to clear the organisation default voice.
    voice_settings: Optional[VoiceSettings] = None
    #: Send null to clear the organisation hand-off destinations.
    handoff_settings: Optional[HandoffSettings] = None
    #: Which events to send. Null (or omitted when never set) means all.
    webhook_events: Optional[list[WebhookEvent]] = None
    low_balance_threshold: Optional[Annotated[Decimal, Field(ge=0, le=1_000_000)]] = None
    #: Send null to clear it.
    default_process_id: Optional[int] = None

    # Write-only. Omit to leave unchanged; send "" to clear.
    vapi_api_key: Optional[Annotated[str, Field(max_length=512)]] = None
    crm_api_key: Optional[Annotated[str, Field(max_length=512)]] = None
    chatwoot_access_token: Optional[Annotated[str, Field(max_length=512)]] = None
    #: The secret Chatwoot shows for the webhook it sends us; verifies each event.
    chatwoot_webhook_secret: Optional[Annotated[str, Field(max_length=512)]] = None
    #: Signs every delivery. Give the same value to the receiving system.
    webhook_secret: Optional[Annotated[str, Field(max_length=512)]] = None
    elevenlabs_api_key: Optional[Annotated[str, Field(max_length=512)]] = None
    crazytel_api_key: Optional[Annotated[str, Field(max_length=512)]] = None


class VapiConnectionTest(Schema):
    """Optional key to probe before it is saved.

    Omitted means test the key already stored for the organisation.
    """

    api_key: Optional[Annotated[str, Field(max_length=512)]] = None


# =============================================================== webhooks
class WebhookEventOut(Schema):
    event: WebhookEvent
    description: str


class WebhookDeliveryOut(Schema):
    id: int
    event_id: str
    event: WebhookEvent
    url: str
    status: WebhookDeliveryStatus
    attempts: int
    next_attempt_at: Optional[datetime]
    last_attempt_at: Optional[datetime]
    last_status_code: Optional[int]
    last_error: Optional[str]
    delivered_at: Optional[datetime]
    created_at: Optional[datetime] = None


class WebhookDeliveryDetailOut(WebhookDeliveryOut):
    payload: dict[str, Any]


class WebhookTestOut(Schema):
    delivered: bool
    status_code: Optional[int]
    error: Optional[str]
    delivery_id: int


# =============================================================== automations
CONDITION_OPERATORS = ("eq", "neq", "in", "not_in", "gt", "gte", "lt", "lte", "contains", "exists", "not_exists")


class RuleCondition(Schema):
    """One test against a field of the event's data. All of a rule's hold."""

    #: Dot path into the event data, e.g. ``outcome`` or ``progress.total_leads``.
    field: Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$")]
    op: Annotated[str, Field(max_length=16)]
    #: Absent for exists / not_exists. A list for in / not_in.
    value: Optional[Any] = None

    @field_validator("op")
    @classmethod
    def _known_operator(cls, value: str) -> str:
        if value not in CONDITION_OPERATORS:
            raise ValueError(f"Unknown operator {value!r}. Choose one of {', '.join(CONDITION_OPERATORS)}.")
        return value

    @model_validator(mode="after")
    def _value_shape(self) -> "RuleCondition":
        if self.op in ("in", "not_in") and not isinstance(self.value, list):
            raise ValueError(f"{self.op} needs a list of values.")
        if self.op in ("exists", "not_exists") and self.value is not None:
            raise ValueError(f"{self.op} takes no value.")
        if self.op in ("gt", "gte", "lt", "lte") and not isinstance(self.value, (int, float)):
            raise ValueError(f"{self.op} needs a number.")
        return self


class AutomationRuleCreate(Schema):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    enabled: bool = True
    event: WebhookEvent
    conditions: Annotated[list[RuleCondition], Field(max_length=10)] = Field(default_factory=list)
    action: AutomationAction
    action_params: dict[str, Any] = Field(default_factory=dict)


class AutomationRuleUpdate(Schema):
    name: Optional[Annotated[str, Field(min_length=1, max_length=120)]] = None
    enabled: Optional[bool] = None
    event: Optional[WebhookEvent] = None
    conditions: Optional[Annotated[list[RuleCondition], Field(max_length=10)]] = None
    action: Optional[AutomationAction] = None
    action_params: Optional[dict[str, Any]] = None


class AutomationRuleOut(Schema):
    id: int
    name: str
    enabled: bool
    event: WebhookEvent
    conditions: list[RuleCondition]
    action: AutomationAction
    action_params: dict[str, Any]
    last_run_at: Optional[datetime]
    run_count: int
    created_at: Optional[datetime] = None


class AutomationRunOut(Schema):
    id: int
    rule_id: int
    event: WebhookEvent
    event_id: str
    outcome: AutomationRunOutcome
    detail: Optional[str]
    created_at: Optional[datetime] = None


class EventFieldOut(Schema):
    """A field a rule may test, for one event, read from the event's schema."""

    path: str
    type: str


class AutomationEventOut(Schema):
    event: WebhookEvent
    description: str
    fields: list[EventFieldOut]
    #: Which actions make sense for this event — a contact action needs an
    #: event that carries a contact.
    actions: list[AutomationAction]


# =============================================================== api keys
class ApiKeyOut(Schema):
    id: int
    name: str
    key_prefix: str
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    is_active: bool


class ApiKeyCreateRequest(Schema):
    name: Annotated[str, Field(min_length=1, max_length=255)]
    expires_in_days: Optional[Annotated[int, Field(ge=1, le=730)]] = None


class ApiKeyCreatedOut(Schema):
    """The only time the key itself is ever returned."""

    key: str
    api_key: ApiKeyOut
    warning: str = (
        "Copy this key now. It is stored only as a hash and cannot be shown again."
    )


# =============================================================== supervision
class LiveCallOut(Schema):
    call_id: int
    provider_call_id: Optional[str]
    agent_user_id: Optional[int]
    contact_id: Optional[int]
    to_number: str
    from_number: Optional[str]
    status: CallStatus
    started_at: Optional[datetime]
    duration_seconds: Optional[int]
    campaign_id: Optional[int]
    #: Present only when the voice provider supplied one. Never inferred.
    sentiment_score: Optional[float] = None
    sentiment_label: Optional[str] = None


class SuperviseRequest(Schema):
    call_id: int
    mode: SupervisorMode


class SupervisionOut(Schema):
    session_id: int
    mode: SupervisorMode
    status: str
    conference: str
    supervisor_call_sid: Optional[str]


class TransferRequest(Schema):
    """Exactly one of a colleague, a number, or a SIP address."""

    call_id: int
    target_user_id: Optional[int] = None
    target_phone: Optional[Annotated[str, Field(max_length=64)]] = None
    #: A PBX extension or queue, e.g. sip:2001@pbx.example.com.
    target_sip_uri: Optional[Annotated[str, Field(max_length=255)]] = None
    notes: Optional[Annotated[str, Field(max_length=2000)]] = None

    @field_validator("target_sip_uri")
    @classmethod
    def _sip_shape(cls, value: Optional[str]) -> Optional[str]:
        return validate_sip_uri(value) if value and value.strip() else None

    @model_validator(mode="after")
    def _one_target(self) -> "TransferRequest":
        chosen = [
            item for item in (self.target_user_id, self.target_phone, self.target_sip_uri)
            if item not in (None, "")
        ]
        if len(chosen) != 1:
            raise ValueError("Choose exactly one of a colleague, a number, or a SIP address.")
        return self


class WarmTransferActionRequest(Schema):
    transfer_id: int
    bridge: bool


class HoldRequest(Schema):
    call_id: int
    on_hold: bool


# =============================================================== inbox
class ConversationOut(Schema):
    id: int
    status: str
    channel: str
    contact_name: str
    contact_phone: Optional[str]
    contact_email: Optional[str]
    last_message: Optional[str]
    last_activity_at: Optional[datetime]
    unread_count: int
    contact_id: Optional[int] = Field(default=None, alias="customer_id")


class ConversationMessageOut(Schema):
    id: int
    content: str
    author: str
    author_name: Optional[str]
    created_at: Optional[datetime]
    private: bool


class SendMessageRequest(Schema):
    content: Annotated[str, Field(min_length=1, max_length=8000)]
    private: bool = False


# =============================================================== stats
class StatsOverviewOut(Schema):
    period_days: int
    calls: dict[str, Any]
    contacts: dict[str, int]
    campaigns: dict[str, int]
    spend: dict[str, Decimal]


class SeriesPointOut(Schema):
    bucket: str
    calls: int
    connected: int
    talk_seconds: int


class OutcomeCountOut(Schema):
    outcome: CallOutcome
    calls: int
    label: str


# =============================================================== telephony
class VoiceTokenOut(Schema):
    token: str
    identity: str
    expires_in: int

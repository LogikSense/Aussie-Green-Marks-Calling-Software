"""Provider contracts.

The platform integrates four providers with genuinely different shapes: Vapi
orchestrates an AI agent over its own telephony, SignalWire runs an agent
inline via SWML, and Twilio and Telnyx supply numbers and PSTN transport. The
previous code re-derived which one to use at each call site with
``uses_signalwire_ai(settings)`` and carried three near-identical
search-and-purchase blocks inline in the rotation service.

Two narrow capabilities are defined instead, because they are genuinely
separate concerns and not every provider has both:

* :class:`VoiceProvider` — place and observe an AI call.
* :class:`NumberProvider` — search, buy, release and inspect numbers.

Callers depend on these protocols, never on a concrete provider. Adding a
provider means implementing a protocol and registering it; no call site
changes.

Credentials are passed in rather than read from global configuration, because
their ownership differs: a tenant brings their own Vapi key, while carrier
accounts belong to the platform. :class:`ProviderCredentials` carries whichever
applies, so the same code path works for both.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

from app.models.enums import Attestation, CallStatus, Provider


# ------------------------------------------------------------------ requests
@dataclass(frozen=True)
class VoiceSpec:
    """How the agent should sound.

    Both voice engines render speech through ElevenLabs but address it
    differently — Vapi takes a structured voice object, SignalWire takes an
    ``elevenlabs.<voice>:<model>`` string — so the choice is carried here in
    neutral terms and each adapter renders it in its own dialect. Nothing in
    this shape is engine-specific.

    ``stock`` records whether ElevenLabs publishes the voice itself or it
    belongs to the organisation's own library. It decides which engines can
    actually speak it: see :attr:`VoiceProvider.supports_custom_voices`.
    """

    voice_id: str
    #: ElevenLabs TTS model id. Omitted leaves the engine's own default.
    model: Optional[str] = None
    #: BCP-47 tag the agent speaks. SignalWire requires one; Vapi infers it.
    language: Optional[str] = None
    stability: Optional[float] = None
    similarity_boost: Optional[float] = None
    style: Optional[float] = None
    speaker_boost: Optional[bool] = None
    stock: bool = True
    #: Human-readable, for error messages. Never sent to a provider.
    name: Optional[str] = None


@dataclass(frozen=True)
class AgentSpec:
    """What should answer when the call connects.

    Exactly one of ``agent_id`` (a provider-hosted assistant) or ``prompt`` (an
    inline agent definition) is meaningful for a given provider; both are
    carried so a campaign can move between providers without changing shape.
    """

    agent_id: Optional[str] = None
    prompt: Optional[str] = None
    first_message: Optional[str] = None
    #: Values made available to the agent as variables, never spliced into the
    #: prompt text. Keeps contact data as data rather than instruction.
    context: Mapping[str, str] = field(default_factory=dict)
    #: None leaves whatever voice the engine or assistant is already set to,
    #: so adding this field changed no existing behaviour.
    voice: Optional[VoiceSpec] = None


@dataclass(frozen=True)
class OutboundCallRequest:
    to_number: str
    from_number: Optional[str]
    agent: AgentSpec
    #: Our own identifier for the attempt, echoed back by the provider where
    #: supported so a webhook can be joined to a call before its id is known.
    reference: str
    caller_name: Optional[str] = None
    status_callback_url: Optional[str] = None
    report_callback_url: Optional[str] = None
    #: Provider-side number identifier, where the provider owns the number
    #: (Vapi's phoneNumberId) rather than accepting an E.164 caller ID.
    from_number_id: Optional[str] = None
    max_duration_seconds: Optional[int] = None


@dataclass(frozen=True)
class PlacedCall:
    provider_call_id: str
    status: CallStatus
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CallSnapshot:
    """A provider's view of a call, normalised.

    ``ended_reason`` stays raw on purpose: classification into a commercial
    outcome is the job of :mod:`app.providers.outcomes`, which is shared, so
    each provider adapter does not get to invent its own vocabulary.
    """

    provider_call_id: str
    status: CallStatus
    ended_reason: Optional[str] = None
    answered: Optional[bool] = None
    started_at: Optional[datetime] = None
    answered_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    duration_seconds: Optional[int] = None
    recording_url: Optional[str] = None
    transcript: Optional[str] = None
    summary: Optional[str] = None
    sentiment_score: Optional[float] = None
    sentiment_label: Optional[str] = None
    #: Provider-reported cost in its own currency, when it reports one.
    provider_cost: Optional[float] = None
    raw: Mapping[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------- numbers
@dataclass(frozen=True)
class AvailableNumber:
    phone_number: str
    friendly_name: str
    locality: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    #: Monthly cost where the provider exposes it, so the UI can show a price
    #: rather than a blank field.
    monthly_cost: Optional[float] = None
    capabilities: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PurchasedNumber:
    phone_number: str
    provider_sid: str
    friendly_name: Optional[str] = None
    locality: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    capabilities: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AttestationInfo:
    """STIR/SHAKEN standing as reported by the carrier.

    ``source`` records which API answered, and ``checked_at`` when. A value
    without both is not evidence and is not stored.
    """

    level: Attestation
    source: str
    checked_at: datetime
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderCredentials:
    """Whatever the provider authenticates with.

    ``tenant_owned`` distinguishes a key the customer supplied from a platform
    carrier account, which governs whether a failure is the tenant's to fix or
    ours.
    """

    api_key: Optional[str] = None
    account_sid: Optional[str] = None
    auth_token: Optional[str] = None
    project_id: Optional[str] = None
    space_url: Optional[str] = None
    tenant_owned: bool = False

    @property
    def is_present(self) -> bool:
        return any((self.api_key, self.auth_token, self.account_sid))


# ----------------------------------------------------------------- protocols
@runtime_checkable
class VoiceProvider(Protocol):
    """Places AI calls and reports on them."""

    name: Provider
    #: True when the provider dials from an E.164 caller ID we own; False when
    #: it owns the number and is addressed by its own identifier.
    uses_owned_caller_id: bool
    #: True when the engine resolves any ElevenLabs voice id in the connected
    #: account, cloned and designed voices included; False when it resolves
    #: only ElevenLabs' stock catalogue. Declared by the adapter because it is
    #: a fact about the engine, so no call site has to know which is which.
    supports_custom_voices: bool

    async def place_call(self, request: OutboundCallRequest) -> PlacedCall:
        """Start an outbound call. Raises ProviderError on refusal."""

    async def fetch_call(self, provider_call_id: str) -> CallSnapshot:
        """Current provider state for a call."""

    async def cancel_call(self, provider_call_id: str) -> bool:
        """Best-effort cancellation of a call not yet answered."""

    def parse_webhook(self, payload: Mapping[str, Any]) -> Optional[CallSnapshot]:
        """Normalise a provider callback, or None when it is not about a call."""


@runtime_checkable
class NumberProvider(Protocol):
    """Manages phone-number inventory at a carrier."""

    name: Provider

    async def search_numbers(
        self, *, country: str, area_code: Optional[str] = None, limit: int = 20
    ) -> list[AvailableNumber]:
        ...

    async def purchase_number(
        self, phone_number: str, *, voice_url: Optional[str] = None
    ) -> PurchasedNumber:
        ...

    async def release_number(self, provider_sid: str) -> bool:
        ...

    async def list_owned_numbers(self, *, limit: int = 100) -> list[PurchasedNumber]:
        ...

    async def fetch_attestation(self, phone_number: str) -> Optional[AttestationInfo]:
        """Read the number's STIR/SHAKEN standing.

        Returns None when the carrier exposes no such API, which is honest:
        the platform then reports the attestation as unknown rather than
        assuming a level.
        """

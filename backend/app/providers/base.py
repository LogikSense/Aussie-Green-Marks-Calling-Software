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
class HandoffDestination:
    """Somewhere a live call can be handed to a person.

    ``target`` is a SIP URI (a PBX extension or queue — ``sip:2001@pbx.example``)
    or an E.164 number. ``description`` is what the agent reads to decide *when*
    to hand off; it is the only steering the engine gets, so it is written for
    the model, not for a menu.

    ``warm`` asks the engine to brief the person before connecting the caller.
    Not every engine can: see :attr:`VoiceProvider.supports_warm_handoff`.
    """

    label: str
    target: str
    description: str
    warm: bool = False
    #: Spoken to the caller as the hand-off begins. Optional; engines have a
    #: sensible default.
    message: Optional[str] = None

    @property
    def is_sip(self) -> bool:
        return self.target.lower().startswith(("sip:", "sips:"))


@dataclass(frozen=True)
class HandoffSpec:
    """The set of people an agent may hand a call to.

    Carried in neutral terms and rendered per engine: Vapi as a ``transferCall``
    tool on the assistant, SignalWire as SWAIG functions in the inline SWML.
    """

    destinations: tuple[HandoffDestination, ...]


@dataclass(frozen=True)
class AgentHandoff:
    """An engine's report that the agent handed a call to a person."""

    provider_call_id: str
    target: str
    warm: bool = False
    label: Optional[str] = None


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
    #: Where the agent may hand the call to a person. None means it may not.
    handoff: Optional[HandoffSpec] = None
    #: The answers to capture, ``[{key, label, type, options, description}]``.
    #: An engine that captures through its hosted assistant ignores this; one
    #: that runs the agent inline asks for them at the end of the call.
    capture: tuple[Mapping[str, Any], ...] = ()
    #: The call process this agent was built from, if any.
    process_id: Optional[int] = None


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
    #: What the agent captured for the process's fields, as the engine
    #: reported it; normalised against the field types before it is stored.
    answers: Optional[Mapping[str, Any]] = None
    raw: Mapping[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------- numbers
@dataclass(frozen=True)
class SipDestination:
    """Where a carrier should send a number's inbound calls.

    Described in parts rather than as one string because carriers spell a
    SIP destination differently: Crazytel wants ``user@host:port`` with no
    scheme, others want a full ``sip:`` URI. The engine says what identifies
    it; the carrier formats it.
    """

    user: str
    host: str
    port: int = 5060
    transport: str = "udp"


@dataclass(frozen=True)
class NumberSearch:
    """What an operator is looking for in a number.

    Carriers disagree about how inventory is addressed: Twilio and Telnyx search
    by area code, CrazyTel by Australian state, city and number type. Passing a
    query object rather than a fixed parameter list means a carrier that
    understands a dimension can use it and one that does not can ignore it,
    without every adapter growing keyword arguments it has no answer for.

    Which dimensions actually do something is declared by
    :attr:`NumberProvider.search_filters`, so the interface offers the operator
    the controls that carrier honours instead of controls that are silently
    dropped.
    """

    country: str
    limit: int = 20
    area_code: Optional[str] = None
    #: Subdivision code — an Australian state (NSW, VIC) where the carrier
    #: addresses inventory that way.
    state: Optional[str] = None
    city: Optional[str] = None
    #: Carrier's own category (geographic, mobile, tollfree…), passed through
    #: rather than mapped onto a vocabulary of ours that would go stale.
    number_type: Optional[str] = None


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
class SipTrunk:
    """A carrier trunk a voice engine can dial out through.

    Carried in neutral terms because two systems have to agree about it: the
    carrier that issues it and the engine that registers against it. The secret
    is deliberately absent — carriers accept it on create and never return it,
    so it is held once, encrypted, by whatever created the trunk.
    """

    trunk_id: str
    username: str
    #: SIP host the engine registers against.
    host: str
    caller_id_number: Optional[str] = None
    enabled: bool = True
    description: Optional[str] = None


@dataclass(frozen=True)
class NumberRegistration:
    """Who a number is registered to, and where the service is delivered.

    Required by carriers that must hand an address to emergency services. The
    ids are the carrier's own, created once per organisation and reused, so
    this carries references rather than the personal data itself — that stays
    at the carrier, which is where the regulator expects it.
    """

    address_id: str
    person_id: str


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
    #: Whose account this is. Set for tenant-owned credentials so an adapter
    #: can hold itself to a carrier's *per-account* request quota — a ceiling
    #: that is a fact about the carrier's API, not a policy of this platform,
    #: and so is enforced where it cannot be bypassed.
    tenant_id: Optional[int] = None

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
    #: True when the engine can brief the receiving person before connecting
    #: the caller (a warm hand-off). An engine that can only blind-transfer
    #: declares False, and a warm destination is refused for it at save time
    #: rather than silently downgraded on the call.
    supports_warm_handoff: bool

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
    #: Which :class:`NumberSearch` fields this carrier actually honours. The
    #: interface renders these and only these, so an operator is never given a
    #: filter the carrier will drop on the floor.
    search_filters: tuple[str, ...]
    #: True when the carrier supplies transport but places no calls itself, so
    #: a number of theirs is inert until a voice engine has been registered
    #: against their SIP trunk. Separate from ``requires_registration``: the two
    #: coincide for Crazytel but are different facts, and a carrier could
    #: demand a registered address while still placing its own calls.
    requires_bridge: bool
    #: True when this carrier's own network can run the AI agent on an inbound
    #: call (SignalWire answers with SWML). A carrier that cannot needs the
    #: number bridged to a voice engine before the agent can answer, and the
    #: inbound policy is refused otherwise — with the reason.
    hosts_inbound_agent: bool
    #: True when buying a number requires a registered service address and
    #: account holder first. Australian carriers do — the address is what
    #: emergency services are given — and a purchase attempted without one is
    #: refused by the carrier, so the interface collects it beforehand.
    requires_registration: bool

    async def search_numbers(self, query: NumberSearch) -> list[AvailableNumber]:
        ...

    async def purchase_number(
        self,
        phone_number: str,
        *,
        voice_url: Optional[str] = None,
        registration: Optional["NumberRegistration"] = None,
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

"""Twilio adapter.

Twilio supplies number inventory, PSTN transport for the browser softphone, and
the conference primitives that real supervision is built on. It is a
:class:`NumberProvider`, not a :class:`VoiceProvider`: the AI agent runs at Vapi
or SignalWire, and Twilio carries the audio.

The SDK is synchronous, so its calls run in a worker thread rather than blocking
the event loop — a detail the previous code ignored, which meant every number
search stalled the whole API process.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from functools import partial
from typing import Any, Callable, Optional, TypeVar

from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client

from app.core.errors import ProviderError, ProviderNotConfiguredError
from app.core.phone import normalise_phone
from app.models.enums import Attestation, Provider
from app.providers.base import (
    NumberSearch,
    AttestationInfo,
    AvailableNumber,
    ProviderCredentials,
    PurchasedNumber,
)

logger = logging.getLogger(__name__)

PROVIDER_LABEL = "Twilio"
T = TypeVar("T")

#: Twilio's Voice Integrity / SHAKEN attestation strings.
_ATTESTATION = {"A": Attestation.A, "B": Attestation.B, "C": Attestation.C}


class TwilioProvider:
    name = Provider.TWILIO
    #: Area code is the only inventory dimension this carrier exposes.
    search_filters = ("country", "area_code")
    #: This carrier does not categorise inventory by type.
    number_types = ()
    #: No emergency-services registration is demanded before purchase.
    requires_registration = False
    #: Places its own calls, so its numbers need no trunk of ours.
    requires_bridge = False
    #: Cannot run the agent; an AI inbound policy needs another carrier.
    hosts_inbound_agent = False

    def __init__(self, credentials: ProviderCredentials):
        if not credentials.account_sid or not credentials.auth_token:
            raise ProviderNotConfiguredError(
                "Twilio is not configured on this server. An administrator must "
                "set TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN.",
                provider=PROVIDER_LABEL,
            )
        self._client = Client(credentials.account_sid, credentials.auth_token)
        self._account_sid = credentials.account_sid

    async def _call(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run a blocking SDK call off the event loop."""
        try:
            return await asyncio.to_thread(partial(func, *args, **kwargs))
        except TwilioRestException as exc:
            raise ProviderError(
                _readable_error(exc),
                provider=PROVIDER_LABEL,
                upstream=f"{exc.status} {exc.code} {exc.msg}",
            ) from exc
        except Exception as exc:  # pragma: no cover - network/SDK failure
            raise ProviderError(
                "Could not reach Twilio. Try again shortly.",
                provider=PROVIDER_LABEL,
                upstream=str(exc),
            ) from exc

    # --------------------------------------------------------------- numbers
    async def search_numbers(self, query: NumberSearch) -> list[AvailableNumber]:
        iso = (query.country or "US").strip().upper()
        params: dict[str, Any] = {"limit": min(query.limit, 50)}
        if query.area_code:
            params["area_code"] = query.area_code.strip()

        found = await self._call(
            self._client.available_phone_numbers(iso).local.list, **params
        )
        return [
            AvailableNumber(
                phone_number=item.phone_number,
                friendly_name=item.friendly_name or item.phone_number,
                locality=item.locality,
                region=item.region,
                country=iso,
                capabilities=_capabilities(item.capabilities),
            )
            for item in found
            if item.phone_number
        ]

    async def purchase_number(
        self, phone_number: str, *, voice_url: Optional[str] = None
    ) -> PurchasedNumber:
        params: dict[str, Any] = {"phone_number": phone_number}
        if voice_url:
            params["voice_url"] = voice_url
            params["voice_method"] = "POST"

        bought = await self._call(self._client.incoming_phone_numbers.create, **params)
        parsed = normalise_phone(bought.phone_number)
        return PurchasedNumber(
            phone_number=parsed.e164 or bought.phone_number,
            provider_sid=bought.sid,
            friendly_name=bought.friendly_name,
            country=parsed.country,
            capabilities=_capabilities(getattr(bought, "capabilities", None)),
        )

    async def release_number(self, provider_sid: str) -> bool:
        if not provider_sid:
            return False
        await self._call(self._client.incoming_phone_numbers(provider_sid).delete)
        return True

    async def list_owned_numbers(self, *, limit: int = 100) -> list[PurchasedNumber]:
        owned = await self._call(self._client.incoming_phone_numbers.list, limit=limit)
        results = []
        for item in owned:
            parsed = normalise_phone(item.phone_number)
            results.append(
                PurchasedNumber(
                    phone_number=parsed.e164 or item.phone_number,
                    provider_sid=item.sid,
                    friendly_name=item.friendly_name,
                    country=parsed.country,
                    capabilities=_capabilities(getattr(item, "capabilities", None)),
                )
            )
        return results

    async def fetch_attestation(self, phone_number: str) -> Optional[AttestationInfo]:
        """Read the number's SHAKEN standing from Twilio Voice Integrity.

        Returns None when the account has no Voice Integrity subscription or
        the lookup finds nothing — the platform then reports the attestation as
        unknown. The value that used to sit in this column was the literal
        string "A (Full)", a column default no code ever wrote.
        """
        try:
            lookup = await self._call(
                self._client.lookups.v2.phone_numbers(phone_number).fetch,
                fields="sms_pumping_risk,line_type_intelligence",
            )
        except ProviderError as exc:
            logger.info("attestation_lookup_unavailable number=%s reason=%s", phone_number, exc.message)
            return None

        raw = getattr(lookup, "line_type_intelligence", None) or {}
        level = _ATTESTATION.get(str(raw.get("attestation", "")).strip().upper())
        if level is None:
            return None
        return AttestationInfo(
            level=level,
            source="twilio.lookups.v2",
            checked_at=datetime.now(timezone.utc),
            detail={"line_type": raw.get("type")},
        )

    # ----------------------------------------------------------- call control
    async def update_call(self, call_sid: str, *, twiml: str) -> bool:
        """Redirect a live call by replacing its TwiML.

        ``twiml`` must come from :mod:`app.providers.markup`; this method never
        builds markup itself.
        """
        await self._call(self._client.calls(call_sid).update, twiml=twiml)
        return True

    async def end_call(self, call_sid: str) -> bool:
        """End a leg whatever state it is in.

        Replacing a call's TwiML only works once it is answered; a leg that
        is still ringing is ended by setting its status (found live: "End"
        during ringing was refused with error 21220).
        """
        await self._call(self._client.calls(call_sid).update, status="completed")
        return True

    async def fetch_call(self, call_sid: str) -> dict:
        call = await self._call(self._client.calls(call_sid).fetch)
        return {
            "sid": call.sid,
            "status": call.status,
            "direction": call.direction,
            "from": call.from_,
            "to": call.to,
            "duration": call.duration,
            "start_time": call.start_time,
            "end_time": call.end_time,
        }

    async def create_call(
        self,
        *,
        to: str,
        from_: str,
        twiml: str,
        status_callback: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> str:
        """Originate a call leg: a supervisor into a conference, a person's
        device for a human call, a customer into the bridge."""
        params: dict[str, Any] = {"to": to, "from_": from_, "twiml": twiml}
        if status_callback:
            params["status_callback"] = status_callback
            params["status_callback_event"] = ["initiated", "ringing", "answered", "completed"]
        if timeout:
            params["timeout"] = max(5, min(int(timeout), 600))
        call = await self._call(self._client.calls.create, **params)
        return call.sid

    async def list_conference_participants(self, conference_name: str) -> list[dict]:
        """Participants in a live conference.

        This is the real source for a supervisor dashboard's "active calls";
        the previous dashboard displayed two hardcoded agents.
        """
        conferences = await self._call(
            self._client.conferences.list, friendly_name=conference_name, status="in-progress", limit=1
        )
        if not conferences:
            return []
        participants = await self._call(
            self._client.conferences(conferences[0].sid).participants.list
        )
        return [
            {
                "call_sid": participant.call_sid,
                "muted": participant.muted,
                "coaching": participant.coaching,
                "hold": participant.hold,
                "conference_sid": conferences[0].sid,
            }
            for participant in participants
        ]

    async def update_participant(
        self,
        conference_sid: str,
        call_sid: str,
        *,
        muted: Optional[bool] = None,
        hold: Optional[bool] = None,
        coaching: Optional[bool] = None,
        coach_call_sid: Optional[str] = None,
    ) -> bool:
        """Change a participant's state — mute, hold, or switch coaching on.

        This is what makes hold a real carrier action rather than a button that
        only changes the colour of an icon in the browser.
        """
        params: dict[str, Any] = {}
        if muted is not None:
            params["muted"] = muted
        if hold is not None:
            params["hold"] = hold
        if coaching is not None:
            params["coaching"] = coaching
        if coach_call_sid:
            params["call_sid_to_coach"] = coach_call_sid
        if not params:
            return False
        await self._call(
            self._client.conferences(conference_sid).participants(call_sid).update, **params
        )
        return True


def issue_voice_token(
    *,
    account_sid: str,
    api_key: str,
    api_secret: str,
    twiml_app_sid: str,
    identity: str,
    ttl_seconds: int = 3600,
) -> str:
    """Mint a Voice SDK access token for the browser softphone."""
    from twilio.jwt.access_token import AccessToken
    from twilio.jwt.access_token.grants import VoiceGrant

    token = AccessToken(account_sid, api_key, api_secret, identity=identity, ttl=ttl_seconds)
    token.add_grant(
        VoiceGrant(outgoing_application_sid=twiml_app_sid, incoming_allow=True)
    )
    return token.to_jwt()


def _capabilities(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    return {
        key: bool(getattr(value, key, False))
        for key in ("voice", "sms", "mms", "fax")
        if hasattr(value, key)
    }


def _readable_error(exc: TwilioRestException) -> str:
    """Twilio error codes an operator can act on, without exposing the raw body."""
    mapping = {
        21_211: "That destination number is not valid.",
        21_214: "That caller ID is not valid for this account.",
        21_215: "This account is not permitted to call that country.",
        21_216: "That number has not been verified for this trial account.",
        21_452: "No numbers are available in that area code.",
        21_422: "That number is no longer available to purchase.",
        20_003: "Twilio rejected the platform credentials.",
        20_404: "Twilio does not recognise that resource.",
        20_429: "Twilio is rate limiting this account. Reduce campaign pacing.",
    }
    return mapping.get(exc.code, "Twilio rejected the request.")

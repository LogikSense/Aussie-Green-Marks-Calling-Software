"""Crazytel adapter.

Crazytel is an Australian carrier. It sells the thing this platform is short of
for an Australian client — local geographic and *mobile* DIDs at Australian
prices — and it sells the transport to use them: a SIP trunk that Vapi can dial
out through ("AI Bridge").

What it deliberately is **not** is a voice engine. There is no call-origination
endpoint, no call control and no webhook of any kind in the API. So this class
implements :class:`~app.providers.base.NumberProvider` only. Calls on a Crazytel
number are placed by Vapi over the trunk, and their outcomes arrive through
Vapi's webhooks exactly as they already do.

Three things about this carrier shape the code:

* **Buying a number needs a registered address and account holder.** The
  address is what is handed to emergency services, and Crazytel's own docs put
  the legal responsibility for its accuracy on the account. ``purchase_number``
  therefore refuses without one rather than sending a request the carrier will
  reject.
* **Inventory is addressed by state, city and number type**, not by area code.
  That is why :class:`~app.providers.base.NumberSearch` exists.
* **The trunk password is write-only.** It is accepted on create and never
  returned, so whatever generates it must keep it or the trunk can never be
  registered with a voice engine again.

Credentials are tenant-owned: the organisation brings its own Crazytel account,
so carrier billing and the 60-request-per-minute quota are theirs.
"""
from __future__ import annotations

import logging
import secrets
import string
from typing import Any, Mapping, Optional

import httpx

from app.core.errors import ProviderError, ProviderNotConfiguredError, ValidationError
from app.core.phone import normalise_phone
from app.core.ratelimit import CRAZYTEL_PER_TENANT, limiter
from app.models.enums import Attestation, Provider
from app.providers.base import (
    AttestationInfo,
    AvailableNumber,
    NumberRegistration,
    NumberSearch,
    ProviderCredentials,
    PurchasedNumber,
    SipTrunk,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://www.crazytel.io/api"
PROVIDER_LABEL = "Crazytel"

#: The carrier's published account-wide ceiling, for reference. What this
#: adapter actually holds itself to is ``CRAZYTEL_PER_TENANT``, set a little
#: below it so a busy screen cannot spend an organisation's whole minute and
#: make their next purchase fail at the carrier.
RATE_LIMIT_PER_MINUTE = 60

#: The carrier caps a search response at ten regardless of what is asked for.
#: Stated here so the interface can say "ten at a time" rather than appearing
#: to have found only ten numbers in the whole of New South Wales.
MAX_SEARCH_RESULTS = 10

#: Countries whose inventory this carrier sells.
SUPPORTED_COUNTRIES = ("AU", "NZ")

#: ``number_type`` values the carrier understands. Mobile matters commercially:
#: an Australian mobile caller ID is answered at a very different rate from a
#: landline, and no other carrier in this platform sells AU mobile DIDs.
NUMBER_TYPES = ("geographic", "mobile", "special-rate", "tollfree")

#: Route types accepted by the DID configuration endpoint. Only the two this
#: platform uses are named; the carrier accepts more.
ROUTE_DEVICE = "device"
ROUTE_URI = "uri"


class CrazytelProvider:
    name = Provider.CRAZYTEL
    #: Categories this carrier sells, published so the interface offers exactly
    #: these rather than keeping a second copy that can drift.
    number_types = NUMBER_TYPES
    #: Inventory is addressed geographically and by category, never by area
    #: code — Australian numbering does not work that way.
    search_filters = ("country", "state", "city", "number_type")
    #: Emergency-services registration is mandatory before purchase.
    requires_registration = True
    #: Sells transport, not origination — there is no call-placing endpoint in
    #: this API at all — so a number here cannot dial until a voice engine has
    #: been registered against the trunk.
    requires_bridge = True
    #: Transport only; AI inbound is reached by bridging the DID to Vapi.
    hosts_inbound_agent = False

    def __init__(self, credentials: ProviderCredentials, *, timeout: float = 30.0):
        key = (credentials.api_key or "").strip()
        if not key:
            raise ProviderNotConfiguredError(
                "No Crazytel API key is configured. Add one under Settings "
                "before buying Australian numbers.",
                provider=PROVIDER_LABEL,
            )
        self._key = key
        self._timeout = timeout
        # The quota is per Crazytel account, and each organisation brings its
        # own, so the bucket is the organisation. Without an account to attribute
        # calls to there is nothing meaningful to count, and the carrier's own
        # 429 remains the backstop.
        self._quota_bucket = (
            str(credentials.tenant_id) if credentials.tenant_id is not None else None
        )

    # ------------------------------------------------------------- transport
    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        # Held just under the carrier's published ceiling. Enforced here rather
        # than at the routes so that a background sync, a rotation and an
        # operator browsing numbers all draw on the same budget — which is what
        # the carrier actually counts.
        if self._quota_bucket is not None:
            limiter.check("crazytel", self._quota_bucket, CRAZYTEL_PER_TENANT)

        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.request(
                    method,
                    f"{BASE_URL}{path}",
                    headers={
                        # Documented as a header rather than a body field
                        # precisely so the key does not end up in request logs.
                        "x-crazytel-api-key": self._key,
                        "Accept": "application/json",
                    },
                    **kwargs,
                )
        except httpx.HTTPError as exc:
            raise ProviderError(
                "Could not reach Crazytel. Try again shortly.",
                provider=PROVIDER_LABEL,
                upstream=str(exc),
            ) from exc

        if response.status_code == 401:
            raise ProviderError(
                "The Crazytel API key was rejected. Check it under Settings.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if response.status_code == 403:
            raise ProviderError(
                "The Crazytel API key is valid but is not permitted to do that. "
                "Check the key's permissions in the Crazytel portal.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if response.status_code == 429:
            raise ProviderError(
                f"Crazytel is rate limiting this account "
                f"({RATE_LIMIT_PER_MINUTE} requests a minute). Try again shortly.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if response.status_code >= 400:
            raise ProviderError(
                _readable_error(response),
                provider=PROVIDER_LABEL,
                upstream=response.text[:1000],
            )

        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError(
                "Crazytel returned a response that could not be read.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            ) from exc

    # --------------------------------------------------------------- numbers
    async def search_numbers(self, query: NumberSearch) -> list[AvailableNumber]:
        country = (query.country or "AU").strip().upper()
        if country not in SUPPORTED_COUNTRIES:
            raise ValidationError(
                f"Crazytel sells numbers in {' and '.join(SUPPORTED_COUNTRIES)}, "
                f"not {country}."
            )

        params: dict[str, Any] = {"country": country}
        for key, value in (
            ("state", query.state),
            ("city", query.city),
            ("number_type", query.number_type),
        ):
            if value and value.strip():
                params[key] = value.strip()

        payload = await self._request(
            "GET", "/v1/phone-numbers/available-numbers/", params=params
        )
        # The carrier returns at most ten; honour a smaller ask, never claim a
        # larger one was satisfied.
        return [
            _available(item)
            for item in _as_list(payload)[: min(query.limit, MAX_SEARCH_RESULTS)]
            if item.get("did_number")
        ]

    async def purchase_number(
        self,
        phone_number: str,
        *,
        voice_url: Optional[str] = None,
        registration: Optional[NumberRegistration] = None,
    ) -> PurchasedNumber:
        """Buy a DID.

        ``voice_url`` is ignored: this carrier routes inbound calls to a
        configured destination — a trunk, a URI — rather than fetching a
        document from a URL the way Twilio and SignalWire do. Inbound routing is
        set separately by :meth:`route_number`, once there is a trunk to route
        to.
        """
        if registration is None:
            raise ValidationError(
                "Crazytel requires a registered service address and account "
                "holder before a number can be bought. Add them under Settings."
            )

        did = _did(phone_number)
        await self._request(
            "POST",
            "/v1/phone-numbers/purchase",
            json={
                "did_number": did,
                "address_id": registration.address_id,
                "person_id": registration.person_id,
                # Parked on congestion until a trunk exists. A number that
                # answers into nothing is worse than one that is plainly not
                # yet in service, and this platform dials *out* — inbound is
                # configured deliberately, never by default.
                "primary_route": "congestion",
                "primary_destination": "",
            },
        )

        # The purchase response is only a confirmation message, so the record is
        # written from what the carrier reports it now owns rather than from
        # what we asked for.
        for owned in await self.list_owned_numbers():
            if _digits(owned.phone_number) == _digits(did):
                return owned

        raise ProviderError(
            "Crazytel accepted the purchase but does not list the number as "
            "owned yet. Check the Crazytel portal before retrying.",
            provider=PROVIDER_LABEL,
        )

    async def release_number(self, provider_sid: str) -> bool:
        """Give the number back.

        Crazytel addresses a DID by the number itself rather than by a separate
        identifier, so ``provider_sid`` holds the national number.
        """
        await self._request("DELETE", f"/v1/phone-numbers/{_did(provider_sid)}")
        return True

    async def list_owned_numbers(self, *, limit: int = 100) -> list[PurchasedNumber]:
        payload = await self._request("GET", "/v1/phone-numbers")
        return [
            _purchased(item)
            for item in _as_list(payload)[:limit]
            if item.get("did_number")
        ]

    async def fetch_attestation(self, phone_number: str) -> Optional[AttestationInfo]:
        """Crazytel exposes no STIR/SHAKEN API.

        None is the honest answer: the platform then records the attestation as
        unknown rather than assuming a level it has no evidence for. Australia
        does not operate STIR/SHAKEN the way North America does, so this is
        expected rather than a gap in the integration.
        """
        return None

    async def route_to_uri(self, phone_number: str, *, sip_host: str) -> bool:
        """Send this DID's inbound calls to a SIP host, addressed by the DID.

        Composed as ``sip:<national number>@<host>``: the engine identifies the
        called number from the request URI's user part. ``uri`` is the route
        type Crazytel documents for this; the destination string's exact
        format is not documented beyond that and must be confirmed on a live
        account — flagged in the build list.
        """
        did = _did(phone_number)
        return await self.route_number(
            phone_number, route=ROUTE_URI, destination=f"sip:{did}@{sip_host}"
        )

    async def route_number(
        self, phone_number: str, *, route: str, destination: str
    ) -> bool:
        """Point a DID's inbound calls somewhere.

        Separate from purchase because the destination usually does not exist
        yet when the number is bought — a trunk is created afterwards.
        """
        await self._request(
            "PATCH",
            "/v1/phone-numbers",
            json={
                "did_number": _did(phone_number),
                "primary_route": route,
                "primary_destination": destination,
            },
        )
        return True

    # -------------------------------------------------- account registration
    async def list_addresses(self) -> list[dict]:
        return _as_list(await self._request("GET", "/v1/account/address"))

    async def create_address(self, fields: Mapping[str, Any]) -> str:
        payload = await self._request(
            "POST", "/v1/account/address/", json=dict(fields)
        )
        return _created_id(payload, what="address")

    async def list_owners(self) -> list[dict]:
        return _as_list(await self._request("GET", "/v1/phone-numbers/owners/"))

    async def create_person(self, fields: Mapping[str, Any]) -> str:
        payload = await self._request("POST", "/v1/account/person/", json=dict(fields))
        return _created_id(payload, what="account holder")

    async def list_states(self, country: str = "AU") -> list[str]:
        """Distinct states with inventory, read from the carrier.

        Derived from what is actually for sale rather than from a list of
        Australian states held here, which would offer an operator a state the
        carrier has no numbers in.
        """
        payload = await self._request(
            "GET", "/v1/phone-numbers/available-numbers/", params={"country": country}
        )
        seen = {
            str(item.get("state")).strip()
            for item in _as_list(payload)
            if item.get("state")
        }
        return sorted(seen)

    async def list_cities(self, state: str) -> list[str]:
        payload = await self._request(
            "GET", f"/v1/phone-numbers/cities/{state.strip()}"
        )
        entries = _as_list(payload)
        return sorted(
            {
                (item.get("city") or item.get("name") or "").strip()
                if isinstance(item, Mapping)
                else str(item).strip()
                for item in entries
            }
            - {""}
        )

    async def balance(self) -> Optional[float]:
        payload = await self._request("GET", "/v1/balance/")
        value = payload.get("balance") if isinstance(payload, Mapping) else None
        return float(value) if isinstance(value, (int, float)) else None

    # ------------------------------------------------------------ sip trunks
    async def list_verified_caller_ids(self) -> list[str]:
        payload = await self._request("GET", "/v1/account/verified-cli/")
        return [
            str(item.get("number")).strip()
            for item in _as_list(payload)
            if item.get("number")
        ]

    async def list_trunks(self) -> list[SipTrunk]:
        payload = await self._request("GET", "/v1/sip-trunks/")
        return [_trunk(item) for item in _as_list(payload) if item.get("id")]

    async def create_trunk(
        self, *, caller_id_number: str, description: str, password: str
    ) -> SipTrunk:
        """Create a trunk for a voice engine to dial out through.

        The caller ID must already be verified with the carrier, and there is no
        API to submit one for verification — so this checks first and says so
        plainly, rather than surfacing the carrier's validation error.

        The password is never returned by the carrier. Whatever calls this is
        responsible for storing it; see :func:`generate_trunk_password`.
        """
        number = _did(caller_id_number)
        verified = {_digits(value) for value in await self.list_verified_caller_ids()}
        if _digits(number) not in verified:
            raise ValidationError(
                f"{caller_id_number} is not a verified caller ID on this Crazytel "
                "account, so a trunk cannot be created for it. Verify it in the "
                "Crazytel portal first — their API has no endpoint for this."
            )

        payload = await self._request(
            "POST",
            "/v1/sip-trunks/",
            json={
                "password": password,
                "caller_id_number": number,
                "enabled": True,
                "description": description[:255],
            },
        )
        if not isinstance(payload, Mapping) or not payload.get("id"):
            raise ProviderError(
                "Crazytel accepted the trunk but returned no identifier.",
                provider=PROVIDER_LABEL,
                upstream=str(payload)[:500],
            )
        return _trunk(payload)

    async def delete_trunk(self, trunk_id: str) -> bool:
        await self._request("DELETE", f"/v1/sip-trunk/{trunk_id}")
        return True

    # ------------------------------------------------------------------ cdrs
    async def call_records(
        self,
        *,
        extension: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict]:
        """Carrier call detail records.

        The only place this platform can see what a call actually cost at the
        carrier, as opposed to what the voice engine charged for it.
        """
        params: dict[str, Any] = {"limit": limit, "type": "*voice"}
        for key, value in (
            ("extension", extension),
            ("start_date", start_date),
            ("end_date", end_date),
        ):
            if value:
                params[key] = value
        return _as_list(await self._request("GET", "/v1/cdrs/", params=params))


# ------------------------------------------------------------------ helpers
def generate_trunk_password() -> str:
    """A password meeting the carrier's stated rule.

    Generated rather than asked for: nobody types this, the carrier never shows
    it again, and it is stored encrypted. Composed so the upper/lower/digit
    requirement is satisfied by construction instead of by retrying until a
    random string happens to pass.
    """
    alphabet = string.ascii_letters + string.digits
    body = "".join(secrets.choice(alphabet) for _ in range(20))
    return (
        secrets.choice(string.ascii_uppercase)
        + secrets.choice(string.ascii_lowercase)
        + secrets.choice(string.digits)
        + body
    )


def _as_list(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, Mapping)]
    if isinstance(payload, Mapping):
        for key in ("data", "results", "items"):
            nested = payload.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, Mapping)]
    return []


def _digits(value: str) -> str:
    return "".join(character for character in str(value) if character.isdigit())


def _did(value: str) -> str:
    """The carrier's own spelling of a number.

    Crazytel identifies DIDs in national form without a leading plus, so an
    E.164 value from this platform is converted rather than sent as-is.
    """
    candidate = (value or "").strip()
    if not candidate:
        raise ValidationError("No phone number was given.")
    return candidate.lstrip("+")


def _e164(value: Any, country: Optional[str]) -> str:
    """The platform's spelling of a carrier number.

    Parsed against the number's own country rather than assumed, so a New
    Zealand DID is not silently read as Australian.
    """
    raw = str(value or "").strip()
    parsed = normalise_phone(raw if raw.startswith("+") else f"+{raw}", country)
    if parsed.is_valid and parsed.e164:
        return parsed.e164
    fallback = normalise_phone(raw, country or "AU")
    if fallback.is_valid and fallback.e164:
        return fallback.e164
    raise ProviderError(
        f"Crazytel returned a number that could not be read: {raw[:32]}",
        provider=PROVIDER_LABEL,
    )


def _available(item: Mapping[str, Any]) -> AvailableNumber:
    country = (item.get("country") or "AU").strip().upper()
    number = _e164(item.get("did_number"), country)
    return AvailableNumber(
        phone_number=number,
        friendly_name=number,
        locality=item.get("city"),
        region=item.get("state"),
        country=country,
        monthly_cost=_money(item.get("monthly_fee")),
        capabilities={
            "number_type": item.get("number_type"),
            "max_channels": item.get("max_channels"),
            "setup_fee": _money(item.get("setup_fee")),
        },
    )


def _purchased(item: Mapping[str, Any]) -> PurchasedNumber:
    country = (item.get("country") or "AU").strip().upper()
    number = _e164(item.get("did_number"), country)
    return PurchasedNumber(
        phone_number=number,
        # The carrier has no separate identifier for a DID; the number is the
        # key, so that is what is stored to release or reconfigure it later.
        provider_sid=_did(str(item.get("did_number"))),
        friendly_name=item.get("description") or number,
        locality=item.get("city"),
        region=item.get("state"),
        country=country,
        capabilities={
            "number_type": item.get("number_type"),
            "max_channels": item.get("max_channels"),
            "monthly_fee": _money(item.get("monthly_fee")),
            "primary_route": item.get("primary_route"),
            "primary_destination": item.get("primary_destination"),
        },
    )


def _trunk(item: Mapping[str, Any]) -> SipTrunk:
    return SipTrunk(
        trunk_id=str(item.get("id") or ""),
        username=str(item.get("username") or ""),
        host=str(item.get("sip_domain") or "").strip(),
        caller_id_number=item.get("caller_id_number") or None,
        enabled=bool(item.get("enabled", True)),
        description=item.get("description") or None,
    )


def _money(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _created_id(payload: Any, *, what: str) -> str:
    identifier = payload.get("id") if isinstance(payload, Mapping) else None
    if not identifier:
        raise ProviderError(
            f"Crazytel accepted the {what} but returned no identifier.",
            provider=PROVIDER_LABEL,
            upstream=str(payload)[:500],
        )
    return str(identifier)


def _readable_error(response: httpx.Response) -> str:
    """Surface the carrier's sentence, not its envelope."""
    try:
        body = response.json()
    except ValueError:
        return "Crazytel rejected the request."
    if isinstance(body, Mapping):
        detail = body.get("detail") or body.get("message")
        if isinstance(detail, str) and detail.strip():
            return f"Crazytel rejected the request: {detail.strip()[:300]}"
        # FastAPI-style validation errors arrive as a list of field problems.
        if isinstance(detail, list) and detail:
            first = detail[0]
            if isinstance(first, Mapping) and first.get("msg"):
                field = ".".join(str(part) for part in (first.get("loc") or [])[-1:])
                return f"Crazytel rejected the request: {field} {first['msg']}"[:300]
    return "Crazytel rejected the request."

"""Telnyx adapter.

Number inventory only. Telnyx's number-orders API is asynchronous — an order is
accepted, then fulfilled — so ``purchase_number`` polls the order to completion
rather than reporting success on acceptance, which is what the previous code
did. A number that never provisions would otherwise appear in the platform's
inventory and be handed out as a caller ID that does not exist.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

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

BASE_URL = "https://api.telnyx.com/v2"
PROVIDER_LABEL = "Telnyx"

ORDER_POLL_ATTEMPTS = 6
ORDER_POLL_INTERVAL_SECONDS = 2.0


class TelnyxProvider:
    name = Provider.TELNYX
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

    def __init__(self, credentials: ProviderCredentials, *, timeout: float = 30.0):
        key = (credentials.api_key or "").strip()
        if not key:
            raise ProviderNotConfiguredError(
                "Telnyx is not configured on this server. An administrator must "
                "set TELNYX_API_KEY.",
                provider=PROVIDER_LABEL,
            )
        if not key.startswith("KEY"):
            raise ProviderNotConfiguredError(
                "The configured Telnyx key is not a v2 API key. Copy a key that "
                "starts with KEY from Mission Control.",
                provider=PROVIDER_LABEL,
            )
        self._key = key
        self._timeout = timeout

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.request(
                    method, f"{BASE_URL}{path}", headers=self._headers, **kwargs
                )
        except httpx.HTTPError as exc:
            raise ProviderError(
                "Could not reach Telnyx. Try again shortly.",
                provider=PROVIDER_LABEL,
                upstream=str(exc),
            ) from exc

        if response.status_code in (401, 403):
            raise ProviderError(
                "Telnyx rejected the platform API key.",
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
        except ValueError:
            return {}

    # --------------------------------------------------------------- numbers
    async def search_numbers(self, query: NumberSearch) -> list[AvailableNumber]:
        params: dict[str, Any] = {
            "filter[country_code]": (query.country or "US").strip().upper(),
            "filter[limit]": min(query.limit, 50),
            "filter[features][]": "voice",
        }
        if query.area_code:
            params["filter[national_destination_code]"] = query.area_code.strip()

        payload = await self._request("GET", "/available_phone_numbers", params=params)
        results: list[AvailableNumber] = []
        for item in payload.get("data", []):
            number = item.get("phone_number")
            if not number:
                continue
            cost = item.get("cost_information") or {}
            results.append(
                AvailableNumber(
                    phone_number=number,
                    friendly_name=number,
                    locality=item.get("locality"),
                    region=item.get("administrative_area"),
                    country=item.get("country_code"),
                    monthly_cost=_number(cost.get("monthly_cost")),
                    capabilities={
                        feature.get("name"): True
                        for feature in item.get("features", [])
                        if isinstance(feature, dict) and feature.get("name")
                    },
                )
            )
        return results

    async def purchase_number(
        self, phone_number: str, *, voice_url: Optional[str] = None
    ) -> PurchasedNumber:
        order = await self._request(
            "POST",
            "/number_orders",
            json={"phone_numbers": [{"phone_number": phone_number}]},
        )
        order_id = (order.get("data") or {}).get("id")
        if not order_id:
            raise ProviderError(
                "Telnyx accepted the order but returned no order id.",
                provider=PROVIDER_LABEL,
                upstream=str(order)[:500],
            )

        status = await self._await_order(order_id)
        if status != "success":
            raise ProviderError(
                f"Telnyx did not complete the number order (status: {status}). "
                "The number has not been charged for; try another number.",
                provider=PROVIDER_LABEL,
                upstream=f"order={order_id} status={status}",
            )

        owned = await self._find_owned(phone_number)
        if owned is None:
            raise ProviderError(
                "Telnyx reported the order complete but the number is not yet "
                "in the account. It may appear shortly; do not re-order.",
                provider=PROVIDER_LABEL,
                upstream=f"order={order_id}",
            )
        return owned

    async def _await_order(self, order_id: str) -> str:
        """Poll until the order settles.

        Reporting success on acceptance, as the previous implementation did,
        put numbers into the inventory that the carrier had not provisioned.
        """
        status = "pending"
        for attempt in range(ORDER_POLL_ATTEMPTS):
            payload = await self._request("GET", f"/number_orders/{order_id}")
            status = str((payload.get("data") or {}).get("status", "")).lower()
            if status in {"success", "failed"}:
                return status
            await asyncio.sleep(ORDER_POLL_INTERVAL_SECONDS * (attempt + 1))
        return status

    async def _find_owned(self, phone_number: str) -> Optional[PurchasedNumber]:
        payload = await self._request(
            "GET", "/phone_numbers", params={"filter[phone_number]": phone_number}
        )
        for item in payload.get("data", []):
            if item.get("phone_number") == phone_number:
                return _purchased(item)
        return None

    async def release_number(self, provider_sid: str) -> bool:
        if not provider_sid:
            return False
        await self._request("DELETE", f"/phone_numbers/{provider_sid}")
        return True

    async def list_owned_numbers(self, *, limit: int = 100) -> list[PurchasedNumber]:
        payload = await self._request(
            "GET", "/phone_numbers", params={"page[size]": min(limit, 250)}
        )
        return [_purchased(item) for item in payload.get("data", []) if item.get("phone_number")]

    async def fetch_attestation(self, phone_number: str) -> Optional[AttestationInfo]:
        """Telnyx exposes SHAKEN standing through number lookup where the
        account is entitled to it; absent that, None keeps the platform honest
        rather than assuming a level."""
        try:
            payload = await self._request(
                "GET",
                f"/number_lookup/{phone_number}",
                params={"type": "caller-name"},
            )
        except ProviderError:
            return None

        raw = (payload.get("data") or {}).get("shaken") or {}
        level = {"A": Attestation.A, "B": Attestation.B, "C": Attestation.C}.get(
            str(raw.get("attestation", "")).strip().upper()
        )
        if level is None:
            return None
        return AttestationInfo(
            level=level,
            source="telnyx.number_lookup",
            checked_at=datetime.now(timezone.utc),
            detail={"verstat": raw.get("verstat")},
        )


def _purchased(item: dict) -> PurchasedNumber:
    number = item.get("phone_number", "")
    parsed = normalise_phone(number)
    return PurchasedNumber(
        phone_number=parsed.e164 or number,
        provider_sid=str(item.get("id") or ""),
        friendly_name=item.get("friendly_name") or number,
        country=parsed.country,
        capabilities={},
    )


def _number(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _readable_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "Telnyx rejected the request."
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        detail = errors[0].get("detail") or errors[0].get("title")
        if detail:
            return f"Telnyx rejected the request: {str(detail)[:300]}"
    return "Telnyx rejected the request."

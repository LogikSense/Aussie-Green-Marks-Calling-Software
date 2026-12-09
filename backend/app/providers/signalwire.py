"""SignalWire adapter.

SignalWire exposes two APIs this platform uses:

* the Compatibility (LaML) API for number inventory, which mirrors Twilio's;
* the Calling API, which accepts an inline SWML document, so an AI agent can be
  defined per call without hosting a publicly reachable webhook.

Credentials are platform-owned: the carrier relationship belongs to us and
numbers are allocated to tenants, so a failure here is ours to fix.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from urllib.parse import urlparse

import httpx

from app.core.errors import ProviderError, ProviderNotConfiguredError
from app.core.phone import normalise_phone
from app.models.enums import Attestation, CallStatus, Provider
from app.providers.base import (
    NumberSearch,
    AttestationInfo,
    AvailableNumber,
    CallSnapshot,
    OutboundCallRequest,
    PlacedCall,
    ProviderCredentials,
    PurchasedNumber,
)
from app.providers.markup import swml_ai_agent

logger = logging.getLogger(__name__)

LAML_VERSION = "2010-04-01"
PROVIDER_LABEL = "SignalWire"

_STATUS = {
    "queued": CallStatus.QUEUED,
    "created": CallStatus.QUEUED,
    "initiated": CallStatus.QUEUED,
    "ringing": CallStatus.RINGING,
    "answered": CallStatus.IN_PROGRESS,
    "in-progress": CallStatus.IN_PROGRESS,
    "completed": CallStatus.COMPLETED,
    "ended": CallStatus.COMPLETED,
    "busy": CallStatus.COMPLETED,
    "no-answer": CallStatus.COMPLETED,
    "failed": CallStatus.FAILED,
    "canceled": CallStatus.CANCELLED,
    "cancelled": CallStatus.CANCELLED,
}


def normalise_space_host(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = f"https://{value}"
    host = (urlparse(value).hostname or "").strip().lower().rstrip(".")
    if host and "." not in host:
        host = f"{host}.signalwire.com"
    return host


class SignalWireProvider:
    name = Provider.SIGNALWIRE
    uses_owned_caller_id = True
    #: Area code is the only inventory dimension this carrier exposes.
    search_filters = ("country", "area_code")
    #: This carrier does not categorise inventory by type.
    number_types = ()
    #: No emergency-services registration is demanded before purchase.
    requires_registration = False
    #: Places its own calls, so its numbers need no trunk of ours.
    requires_bridge = False
    #: Answers inbound with the SWML agent this platform composes.
    hosts_inbound_agent = True
    #: SignalWire renders ElevenLabs speech from its own catalogue of stock
    #: voices. A voice id from the organisation's own ElevenLabs account —
    #: a clone, or a designed voice — does not resolve on the platform, so the
    #: catalogue offered for a SignalWire campaign is narrowed to stock voices
    #: rather than letting the operator pick one that would fail at dial time.
    supports_custom_voices = False
    #: The inline transfer SignalWire's agent performs is a plain connect: it
    #: cannot brief the person first. Warm destinations are refused at save.
    supports_warm_handoff = False

    def __init__(self, credentials: ProviderCredentials, *, timeout: float = 30.0):
        host = normalise_space_host(credentials.space_url or "")
        missing = [
            label
            for label, value in (
                ("SIGNALWIRE_SPACE_URL", host),
                ("SIGNALWIRE_PROJECT_ID", credentials.project_id),
                ("SIGNALWIRE_API_TOKEN", credentials.api_key),
            )
            if not value
        ]
        if missing:
            raise ProviderNotConfiguredError(
                "SignalWire is not configured on this server. An administrator "
                f"must set {', '.join(missing)}.",
                provider=PROVIDER_LABEL,
            )
        self._host = host
        self._project_id = credentials.project_id or ""
        self._token = credentials.api_key or ""
        self._timeout = timeout

    # ------------------------------------------------------------- transport
    @property
    def _auth(self) -> tuple[str, str]:
        return (self._project_id, self._token)

    def _laml_url(self, path: str) -> str:
        suffix = path if path.startswith("/") else f"/{path}"
        return f"https://{self._host}/api/laml/{LAML_VERSION}/Accounts/{self._project_id}{suffix}"

    async def _laml(self, method: str, path: str, **kwargs: Any) -> Any:
        return await self._send(method, self._laml_url(path), **kwargs)

    async def _send(self, method: str, url: str, **kwargs: Any) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.request(method, url, auth=self._auth, **kwargs)
        except httpx.HTTPError as exc:
            raise ProviderError(
                "Could not reach the telephony provider. Try again shortly.",
                provider=PROVIDER_LABEL,
                upstream=str(exc),
            ) from exc

        if response.status_code in (401, 403):
            raise ProviderError(
                "SignalWire rejected the platform credentials. An administrator "
                "must check the Space URL, Project ID and API token scopes.",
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

    # ----------------------------------------------------------------- calls
    async def place_call(self, request: OutboundCallRequest) -> PlacedCall:
        if not request.from_number:
            raise ProviderNotConfiguredError(
                "No SignalWire caller ID is assigned for outbound calls.",
                provider=PROVIDER_LABEL,
            )
        if not request.agent.prompt:
            raise ProviderNotConfiguredError(
                "This campaign has no agent prompt configured.",
                provider=PROVIDER_LABEL,
            )

        params: dict[str, Any] = {
            "from": request.from_number,
            "to": request.to_number,
            "caller_id": request.from_number,
        }
        if request.status_callback_url:
            params["status_url"] = request.status_callback_url
            params["status_events"] = ["answered", "ended"]
        # Echoed back on status callbacks, so an attempt can be matched before
        # its provider id has been persisted.
        params["custom_variables"] = {"platform_reference": request.reference}

        from app.services.processes import hide_phone_from_speech

        prompt, first_message, context = hide_phone_from_speech(
            request.agent.prompt, request.agent.first_message, request.agent.context
        )
        if request.caller_name:
            context.setdefault("contact_name", request.caller_name)

        body = {
            "command": "dial",
            "params": params,
            "swml": swml_ai_agent(
                prompt,
                answer_first=False,
                post_prompt_url=request.report_callback_url,
                context=context,
                voice=request.agent.voice,
                handoff=request.agent.handoff,
                first_message=first_message,
                capture=request.agent.capture,
            ),
        }

        payload = await self._send(
            "POST",
            f"https://{self._host}/api/calling/calls",
            json=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        call_id = (payload or {}).get("id")
        if not call_id:
            raise ProviderError(
                "SignalWire accepted the request but returned no call id.",
                provider=PROVIDER_LABEL,
                upstream=str(payload)[:500],
            )
        return PlacedCall(
            provider_call_id=str(call_id),
            status=_status_from(payload.get("status")),
            raw=payload,
        )

    async def fetch_call(self, provider_call_id: str) -> CallSnapshot:
        payload = await self._laml("GET", f"/Calls/{provider_call_id}.json")
        return self._snapshot(payload)

    async def cancel_call(self, provider_call_id: str) -> bool:
        try:
            await self._laml(
                "POST", f"/Calls/{provider_call_id}.json", data={"Status": "completed"}
            )
            return True
        except ProviderError:
            return False

    def parse_webhook(self, payload: Mapping[str, Any]) -> Optional[CallSnapshot]:
        # Three shapes arrive here: the Calling API's call object, the
        # compatibility API's status form, and the AI end-of-call report.
        if isinstance(payload.get("action"), str) and payload.get("call_log") is not None:
            return self._report_snapshot(payload)
        call = payload.get("call") if isinstance(payload.get("call"), dict) else payload
        if not isinstance(call, dict):
            return None
        call_id = call.get("id") or call.get("call_id") or call.get("CallSid")
        if not call_id:
            return None
        return self._snapshot(call)

    def _report_snapshot(self, payload: Mapping[str, Any]) -> Optional[CallSnapshot]:
        """The AI end-of-call report (``post_prompt_url``).

        Its fields are the agent's, not the call object's: the transcript is
        ``call_log`` turns, the summary is ``post_prompt_data``, and the
        timestamps are Unix microseconds. Previously this arrived and was read
        as a call object, so a completed AI conversation produced a row with
        no transcript, no summary and no times.
        """
        if payload.get("action") != "post_conversation":
            return None
        call_id = _text(payload.get("call_id"))
        if not call_id:
            return None

        started = _micros(payload.get("call_start_date"))
        answered = _micros(payload.get("call_answer_date"))
        ended = _micros(payload.get("call_end_date")) or _micros(payload.get("ai_end_date"))
        duration = (
            int((ended - (answered or started)).total_seconds())
            if ended and (answered or started)
            else None
        )

        turns = payload.get("call_log") if isinstance(payload.get("call_log"), list) else []
        transcript = "\n".join(
            f"{_speaker(turn.get('role'))}: {str(turn.get('content')).strip()}"
            for turn in turns
            if isinstance(turn, Mapping)
            and turn.get("role") in ("user", "assistant")
            and str(turn.get("content") or "").strip()
        ) or None

        post = payload.get("post_prompt_data") if isinstance(payload.get("post_prompt_data"), Mapping) else {}
        answers = _post_prompt_answers(post)
        summary = (
            _text(answers.pop("summary", None)) if answers else None
        ) or _text(post.get("substituted")) or _text(post.get("raw"))

        # The agent answered; whether a person spoke is what the transcript
        # shows. "answered" and "completed" are both in the shared classifier.
        was_answered = bool(answered) or any(
            isinstance(turn, Mapping) and turn.get("role") == "user" for turn in turns
        )
        return CallSnapshot(
            provider_call_id=call_id,
            status=CallStatus.COMPLETED,
            ended_reason="answered" if was_answered else "completed",
            answered=was_answered,
            started_at=started,
            answered_at=answered or started,
            ended_at=ended,
            duration_seconds=duration if duration is None or duration >= 0 else None,
            transcript=transcript,
            summary=summary,
            answers=answers or None,
            raw=dict(payload),
        )

    # --------------------------------------------------------------- numbers
    async def search_numbers(self, query: NumberSearch) -> list[AvailableNumber]:
        iso = (query.country or "US").strip().upper()
        params: dict[str, Any] = {"PageSize": min(query.limit, 50)}
        if query.area_code:
            params["AreaCode"] = query.area_code.strip()

        payload = await self._laml("GET", f"/AvailablePhoneNumbers/{iso}/Local.json", params=params)
        results: list[AvailableNumber] = []
        for item in (payload or {}).get("available_phone_numbers", []):
            number = item.get("phone_number")
            if not number:
                continue
            # The API is asked for one country; anything else is a provider
            # inconsistency and must not reach the buy button.
            if (item.get("iso_country") or iso).strip().upper() != iso:
                continue
            results.append(
                AvailableNumber(
                    phone_number=number,
                    friendly_name=item.get("friendly_name") or number,
                    locality=item.get("locality") or item.get("rate_center"),
                    region=item.get("region"),
                    country=iso,
                    capabilities=item.get("capabilities") or {},
                )
            )
        return results[:limit]

    async def purchase_number(
        self, phone_number: str, *, voice_url: Optional[str] = None
    ) -> PurchasedNumber:
        data: dict[str, str] = {"PhoneNumber": phone_number}
        if voice_url:
            data["VoiceUrl"] = voice_url
            data["VoiceMethod"] = "POST"

        payload = await self._laml("POST", "/IncomingPhoneNumbers.json", data=data)
        return _purchased(payload, fallback_number=phone_number)

    async def release_number(self, provider_sid: str) -> bool:
        if not provider_sid:
            return False
        await self._laml("DELETE", f"/IncomingPhoneNumbers/{provider_sid}.json")
        return True

    async def list_owned_numbers(self, *, limit: int = 100) -> list[PurchasedNumber]:
        payload = await self._laml(
            "GET", "/IncomingPhoneNumbers.json", params={"PageSize": min(limit, 100)}
        )
        return [
            _purchased(item)
            for item in (payload or {}).get("incoming_phone_numbers", [])
            if item.get("phone_number")
        ]

    async def fetch_attestation(self, phone_number: str) -> Optional[AttestationInfo]:
        """SignalWire exposes no per-number attestation lookup on the
        compatibility API, so the platform reports it as unknown rather than
        assuming a level. Returning None here is what keeps the reputation
        score honest."""
        return None

    # -------------------------------------------------------------- mapping
    def _snapshot(self, payload: Mapping[str, Any]) -> CallSnapshot:
        status_value = payload.get("status") or payload.get("Status")
        duration = payload.get("duration") or payload.get("Duration")
        try:
            duration_seconds = int(float(duration)) if duration is not None else None
        except (TypeError, ValueError):
            duration_seconds = None

        status = _status_from(status_value)
        return CallSnapshot(
            provider_call_id=str(
                payload.get("id") or payload.get("sid") or payload.get("CallSid") or ""
            ),
            status=status,
            ended_reason=_text(status_value),
            answered=(duration_seconds or 0) > 0 if status.is_terminal else None,
            started_at=_timestamp(payload.get("start_time") or payload.get("StartTime")),
            answered_at=_timestamp(payload.get("answered_at") or payload.get("AnsweredAt")),
            ended_at=_timestamp(payload.get("end_time") or payload.get("EndTime")),
            duration_seconds=duration_seconds,
            recording_url=_text(payload.get("recording_url")),
            #: SWML post-prompt results arrive on the report callback; the
            #: compatibility call object carries neither transcript nor summary.
            transcript=_text((payload.get("ai_result") or {}).get("transcript"))
            if isinstance(payload.get("ai_result"), dict)
            else None,
            summary=_text((payload.get("ai_result") or {}).get("summary"))
            if isinstance(payload.get("ai_result"), dict)
            else None,
            provider_cost=_number(payload.get("price")),
            raw=dict(payload),
        )


# ----------------------------------------------------------------- helpers
def _micros(value: Any) -> Optional[datetime]:
    """Unix microseconds, as the AI report gives them; 0 means never."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return datetime.fromtimestamp(number / 1_000_000, tz=timezone.utc)


def _speaker(role: Any) -> str:
    return "Assistant" if role == "assistant" else "Caller"


def _purchased(payload: Mapping[str, Any], fallback_number: str = "") -> PurchasedNumber:
    number = payload.get("phone_number") or fallback_number
    parsed = normalise_phone(number)
    return PurchasedNumber(
        phone_number=parsed.e164 or number,
        provider_sid=str(payload.get("sid") or ""),
        friendly_name=payload.get("friendly_name") or number,
        locality=payload.get("locality"),
        region=payload.get("region"),
        country=parsed.country,
        capabilities=payload.get("capabilities") or {},
    )


def _status_from(value: Any) -> CallStatus:
    return _STATUS.get((str(value or "")).strip().lower(), CallStatus.QUEUED)


def _text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value.strip() or None
    return None


def _number(value: Any) -> Optional[float]:
    try:
        return abs(float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _timestamp(value: Any) -> Optional[datetime]:
    text = _text(value)
    if not text:
        return None
    for parse in (
        lambda v: datetime.fromisoformat(v.replace("Z", "+00:00")),
        lambda v: datetime.strptime(v, "%a, %d %b %Y %H:%M:%S %z"),
    ):
        try:
            parsed = parse(text)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _readable_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        errors = body.get("errors")
        first = errors[0] if isinstance(errors, list) and errors else {}
        code = (first.get("code") or "").strip() if isinstance(first, dict) else ""
        if code == "not_routable":
            return (
                "SignalWire cannot route to this destination from this Space. "
                "Enable geographic permissions for the destination country, or "
                "on a trial Space call only verified numbers."
            )
        message = (
            (first.get("message") if isinstance(first, dict) else None)
            or body.get("message")
            or body.get("detail")
        )
        if isinstance(message, str) and message.strip():
            return f"SignalWire rejected the request: {message.strip()[:300]}"
    return "SignalWire rejected the request."


def _post_prompt_answers(post: Mapping[str, Any]) -> Optional[dict]:
    """The JSON object a capturing post-prompt returned, or None.

    SignalWire delivers it ``parsed`` (an object, or a list holding one), or
    only as ``raw`` text — sometimes fenced as a code block — so all three are
    read. A plain-prose summary is not JSON and yields None.
    """
    parsed = post.get("parsed")
    if isinstance(parsed, list):
        parsed = next((item for item in parsed if isinstance(item, Mapping)), None)
    if isinstance(parsed, Mapping):
        return dict(parsed)
    raw = str(post.get("raw") or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`").removeprefix("json").strip()
    if not raw.startswith("{"):
        return None
    try:
        decoded = json.loads(raw)
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None

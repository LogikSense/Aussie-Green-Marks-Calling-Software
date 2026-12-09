"""Vapi adapter.

Vapi hosts both the agent and the telephony, so a call is addressed by
``assistantId`` plus ``phoneNumberId`` rather than by an E.164 caller ID we own.

Credentials are tenant-owned: each organisation brings its own API key, so a
failure here is reported as the tenant's configuration problem, not ours.
"""
from __future__ import annotations

import ipaddress
import logging
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import httpx

from app.core.config import settings
from app.core.errors import ProviderError, ProviderNotConfiguredError
from app.models.enums import CallStatus, Provider
from app.providers.base import (
    AgentHandoff,
    AgentSpec,
    CallSnapshot,
    HandoffSpec,
    OutboundCallRequest,
    PlacedCall,
    ProviderCredentials,
    SipDestination,
    SipTrunk,
    VoiceSpec,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://api.vapi.ai"
PROVIDER_LABEL = "Vapi"
#: Combined mono first: that is the single track a person listens to. Stereo
#: is the fallback when the provider only kept the two-channel file.
_RECORDING_LEAVES = ("mono-recording", "stereo-recording")
_CALL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_RANGE = re.compile(r"bytes=\d*-\d*")

#: Vapi call states mapped onto the platform's vocabulary.
_STATUS = {
    "queued": CallStatus.QUEUED,
    "scheduled": CallStatus.QUEUED,
    "ringing": CallStatus.RINGING,
    "in-progress": CallStatus.IN_PROGRESS,
    "forwarding": CallStatus.IN_PROGRESS,
    "ended": CallStatus.COMPLETED,
}

#: Webhook message types that carry a full call object worth persisting.
_CALL_MESSAGE_TYPES = {"end-of-call-report", "status-update", "hang", "speech-update"}


class VapiProvider:
    name = Provider.VAPI
    uses_owned_caller_id = False
    #: Vapi resolves voices through the ElevenLabs key connected to the Vapi
    #: account, so a voice the organisation cloned works here.
    supports_custom_voices = True
    #: Vapi can brief the receiving person (a spoken summary or message) before
    #: connecting the caller.
    supports_warm_handoff = True

    def __init__(self, credentials: ProviderCredentials, *, timeout: float = 30.0):
        if not credentials.api_key:
            raise ProviderNotConfiguredError(
                "No Vapi API key is configured. Add one under Settings before "
                "placing calls.",
                provider=PROVIDER_LABEL,
            )
        self._api_key = credentials.api_key
        self._timeout = timeout

    # ------------------------------------------------------------- transport
    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.request(
                    method, f"{BASE_URL}{path}", headers=self._headers, **kwargs
                )
        except httpx.HTTPError as exc:
            raise ProviderError(
                "Could not reach the voice provider. Try again shortly.",
                provider=PROVIDER_LABEL,
                upstream=str(exc),
            ) from exc

        if response.status_code == 401:
            raise ProviderError(
                "The Vapi API key was rejected. Check it under Settings.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if response.status_code == 404:
            raise ProviderError(
                "The voice provider does not recognise that call or assistant.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if response.status_code == 429:
            raise ProviderError(
                "The voice provider is rate limiting this account. Reduce campaign pacing.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if response.status_code >= 400:
            raise ProviderError(
                _readable_error(response),
                provider=PROVIDER_LABEL,
                upstream=response.text[:1000],
            )

        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError(
                "The voice provider returned a response that could not be read.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            ) from exc

    # ----------------------------------------------------------------- calls
    async def place_call(self, request: OutboundCallRequest) -> PlacedCall:
        if not request.agent.agent_id:
            raise ProviderNotConfiguredError(
                "This campaign has no Vapi assistant selected.",
                provider=PROVIDER_LABEL,
            )
        if not request.from_number_id:
            raise ProviderNotConfiguredError(
                "No Vapi phone number is configured for outbound calls.",
                provider=PROVIDER_LABEL,
            )

        body: dict[str, Any] = {
            "assistantId": request.agent.agent_id,
            "phoneNumberId": request.from_number_id,
            "customer": {"number": request.to_number},
        }
        if request.caller_name:
            body["customer"]["name"] = request.caller_name
        overrides: dict[str, Any] = dict(_call_behavior())
        # The dialled number is not a variable the agent can read. A script
        # that confirms "the last digits are {{phone}}" otherwise speaks the
        # number on file, or invents one.
        from app.services.processes import hide_phone_from_speech

        prompt, first_message, spoken = hide_phone_from_speech(
            request.agent.prompt, request.agent.first_message, request.agent.context
        )
        if spoken:
            overrides["variableValues"] = spoken
        if first_message:
            overrides["firstMessage"] = first_message
        if prompt:
            if settings.vapi_outbound_waits_for_customer:
                overrides["firstMessageMode"] = "assistant-waits-for-user"
                if first_message:
                    prompt = (
                        f"{prompt}\n\nWhen the customer first speaks, begin with this "
                        f"opening line, word for word: {first_message}"
                    )
            overrides["model"] = {
                "provider": settings.vapi_assistant_model_provider,
                "model": settings.vapi_assistant_model,
                "messages": [{"role": "system", "content": prompt}],
            }
        if request.max_duration_seconds:
            overrides["maxDurationSeconds"] = request.max_duration_seconds
        if (voice := _voice_override(request.agent.voice)) is not None:
            overrides["voice"] = voice
        if overrides:
            body["assistantOverrides"] = overrides

        payload = await self._request("POST", "/call", json=body)
        call_id = (payload or {}).get("id")
        if not call_id:
            raise ProviderError(
                "The voice provider accepted the request but returned no call id.",
                provider=PROVIDER_LABEL,
                upstream=str(payload)[:500],
            )
        return PlacedCall(
            provider_call_id=str(call_id),
            status=_status_from(payload.get("status")),
            raw=payload,
        )

    async def fetch_call(self, provider_call_id: str) -> CallSnapshot:
        payload = await self._request("GET", f"/call/{provider_call_id}")
        return self._snapshot(payload)

    async def open_recording(
        self, provider_call_id: str, *, range_header: Optional[str] = None
    ) -> tuple[httpx.AsyncClient, httpx.Response]:
        """Open the call's audio.

        Vapi keeps recordings in a private bucket. The stored URL is not
        playable, and the signed download it redirects to expires in minutes.
        This asks the API for a fresh redirect and returns the audio response.
        The caller closes both the client and the response.

        The API key is sent only to the Vapi host. It is not forwarded to the
        storage host the redirect names.
        """
        if not _CALL_ID.fullmatch(provider_call_id or ""):
            raise ProviderError(
                "The voice provider has no recording for that call.",
                provider=PROVIDER_LABEL,
            )
        bounded = range_header if range_header and _RANGE.fullmatch(range_header) else None
        client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0))
        try:
            for leaf in _RECORDING_LEAVES:
                upstream = await _open_artifact(
                    client, f"{BASE_URL}/call/{provider_call_id}/{leaf}", self._api_key, bounded
                )
                if upstream.status_code >= 400:
                    await upstream.aclose()
                    continue
                return client, upstream
        except ProviderError:
            await client.aclose()
            raise
        except httpx.HTTPError as exc:
            await client.aclose()
            raise ProviderError(
                "Could not reach the voice provider. Try again shortly.",
                provider=PROVIDER_LABEL,
                upstream=str(exc),
            ) from exc
        await client.aclose()
        raise ProviderError(
            "The voice provider has no recording for that call.",
            provider=PROVIDER_LABEL,
        )

    async def cancel_call(self, provider_call_id: str) -> bool:
        try:
            await self._request(
                "PATCH", f"/call/{provider_call_id}", json={"status": "ended"}
            )
            return True
        except ProviderError:
            # A call that has already ended cannot be cancelled; that is not an
            # error the operator needs to see.
            return False

    async def list_assistants(self) -> list[dict]:
        payload = await self._request("GET", "/assistant")
        return payload if isinstance(payload, list) else payload.get("data", [])

    async def list_phone_numbers(self) -> list[dict]:
        payload = await self._request("GET", "/phone-number")
        return payload if isinstance(payload, list) else payload.get("data", [])

    async def fetch_assistant(self, assistant_id: str) -> dict:
        return await self._request("GET", f"/assistant/{assistant_id}")

    # ------------------------------------------------- platform-managed agents
    async def save_assistant(self, body: Mapping[str, Any], *, assistant_id: Optional[str] = None) -> dict:
        """Create the assistant, or replace its definition when it exists.

        The platform owns these assistants: every save sends the whole
        definition, so anything changed inside Vapi is put back. A missing
        assistant (deleted inside Vapi) is recreated rather than failing a
        save the operator can do nothing about. Returns Vapi's assistant.
        """
        if assistant_id:
            try:
                return await self._request("PATCH", f"/assistant/{assistant_id}", json=dict(body))
            except ProviderError as exc:
                if "recognise" not in exc.message:
                    raise
        return await self._request("POST", "/assistant", json=dict(body))

    async def delete_assistant(self, assistant_id: str) -> None:
        await self._delete_quietly(f"/assistant/{assistant_id}")

    async def save_structured_output(
        self, *, name: str, description: str, schema: Mapping[str, Any], output_id: Optional[str] = None
    ) -> str:
        """The answers to capture, as one Vapi structured output.

        Vapi's recommended way to extract data from a call; results arrive on
        the end-of-call report under ``artifact.structuredOutputs``.
        """
        body = {"name": name[:40], "description": description[:1000], "schema": dict(schema)}
        if output_id:
            try:
                await self._request("PATCH", f"/structured-output/{output_id}", json=body)
                return output_id
            except ProviderError as exc:
                if "recognise" not in exc.message:
                    raise
        payload = await self._request("POST", "/structured-output", json={"type": "ai", **body})
        created = (payload or {}).get("id")
        if not created:
            raise ProviderError(
                "Vapi accepted the answer fields but returned no identifier.",
                provider=PROVIDER_LABEL,
                upstream=str(payload)[:500],
            )
        return str(created)

    async def delete_structured_output(self, output_id: str) -> None:
        await self._delete_quietly(f"/structured-output/{output_id}")

    async def delete_tool(self, tool_id: str) -> None:
        await self._delete_quietly(f"/tool/{tool_id}")

    async def _delete_quietly(self, path: str) -> None:
        # Already gone is the state wanted.
        try:
            await self._request("DELETE", path)
        except ProviderError as exc:
            if "recognise" not in exc.message:
                raise

    # ------------------------------------------------------------ hand-off
    async def ensure_handoff_tool(
        self, handoff: HandoffSpec, *, tool_id: Optional[str] = None
    ) -> str:
        """Create or update the ``transferCall`` tool that renders a hand-off.

        Vapi attaches tools to an assistant by id, so the destinations have to
        exist as a tool first. One tool per settings row, updated in place:
        Vapi replaces ``destinations`` wholesale on PATCH, which is exactly the
        semantics the saved document has.
        """
        body = _handoff_tool_payload(handoff)
        if tool_id:
            try:
                await self._request("PATCH", f"/tool/{tool_id}", json=body)
                return tool_id
            except ProviderError as exc:
                # The tool was deleted on the Vapi side; recreate rather than
                # fail a save the operator cannot do anything about.
                if "recognise" not in exc.message:
                    raise
        payload = await self._request("POST", "/tool", json={"type": "transferCall", **body})
        created = (payload or {}).get("id")
        if not created:
            raise ProviderError(
                "Vapi accepted the hand-off tool but returned no identifier.",
                provider=PROVIDER_LABEL,
                upstream=str(payload)[:500],
            )
        return str(created)

    async def attach_tool(self, assistant_id: str, tool_id: str) -> bool:
        """Make sure the assistant carries the tool.

        Reads the assistant first and writes back its whole ``model`` object:
        Vapi's PATCH does not deep-merge, so sending ``model.toolIds`` alone
        would erase the provider, model name and system prompt with it.
        Returns False when nothing needed changing.
        """
        assistant = await self.fetch_assistant(assistant_id)
        model = dict(assistant.get("model") or {})
        tool_ids = [str(item) for item in (model.get("toolIds") or [])]
        if tool_id in tool_ids:
            return False
        model["toolIds"] = [*tool_ids, tool_id]
        await self._request("PATCH", f"/assistant/{assistant_id}", json={"model": model})
        return True

    async def detach_tool(self, assistant_id: str, tool_id: str) -> bool:
        assistant = await self.fetch_assistant(assistant_id)
        model = dict(assistant.get("model") or {})
        tool_ids = [str(item) for item in (model.get("toolIds") or [])]
        if tool_id not in tool_ids:
            return False
        model["toolIds"] = [item for item in tool_ids if item != tool_id]
        await self._request("PATCH", f"/assistant/{assistant_id}", json={"model": model})
        return True

    def parse_transfer(self, payload: Mapping[str, Any]) -> Optional[AgentHandoff]:
        """A ``transfer-update`` message, or None for anything else.

        This is how the platform learns the *agent* handed a call off — the
        end-of-call report only says ``assistant-forwarded-call``, not to whom.
        """
        message = payload.get("message") if isinstance(payload.get("message"), dict) else None
        if not message or (message.get("type") or "").strip() != "transfer-update":
            return None
        call = message.get("call") if isinstance(message.get("call"), dict) else {}
        call_id = _text(call.get("id"))
        destination = message.get("destination") if isinstance(message.get("destination"), dict) else {}
        if not call_id or not destination:
            return None
        kind = _text(destination.get("type")) or ""
        target = _text(destination.get("sipUri")) if kind == "sip" else _text(destination.get("number"))
        if not target:
            return None
        plan = destination.get("transferPlan") if isinstance(destination.get("transferPlan"), dict) else {}
        return AgentHandoff(
            provider_call_id=call_id,
            target=target,
            warm=str(plan.get("mode") or "").startswith("warm"),
            label=_text(destination.get("description")) or _text(destination.get("message")),
        )

    # ------------------------------------------------- bring-your-own trunks
    async def register_trunk(self, trunk: SipTrunk, *, secret: str) -> str:
        """Teach Vapi to dial out through a carrier's SIP trunk.

        Returns the credential id Vapi will address it by. ``inboundEnabled``
        is false because this platform dials *out*: Vapi's own documentation
        warns that leaving inbound on makes gateway creation fail with some
        carriers, and an inbound gateway would additionally need the carrier's
        numeric IP rather than its hostname.
        """
        if not trunk.host:
            raise ProviderNotConfiguredError(
                "The carrier did not supply a SIP host for that trunk, so it "
                "cannot be registered for outbound calls.",
                provider=PROVIDER_LABEL,
            )

        payload = await self._request(
            "POST",
            "/credential",
            json={
                "provider": "byo-sip-trunk",
                "name": (trunk.description or trunk.username)[:100],
                "gateways": [{"ip": trunk.host, "inboundEnabled": False}],
                # Carriers expect E.164 on the wire; this platform stores E.164
                # and the carrier's own username separately.
                "outboundLeadingPlusEnabled": True,
                "outboundAuthenticationPlan": {
                    "authUsername": trunk.username,
                    "authPassword": secret,
                },
            },
        )
        credential_id = (payload or {}).get("id")
        if not credential_id:
            raise ProviderError(
                "Vapi accepted the SIP trunk but returned no credential id.",
                provider=PROVIDER_LABEL,
                upstream=str(payload)[:500],
            )
        return str(credential_id)

    async def enable_inbound(self, credential_id: str, *, outbound_host: str, inbound_ips: list[str]) -> None:
        """Let the trunk receive calls as well as place them.

        Vapi matches an inbound INVITE to a trunk by the *numeric* source
        address, so the carrier's signalling IPs are listed as inbound
        gateways alongside the hostname used for outbound. The carrier must
        also be told to send the number's calls to Vapi's SIP host — that is
        the carrier adapter's job.
        """
        if not inbound_ips:
            raise ProviderNotConfiguredError(
                "The carrier's SIP host resolved to no public IPv4 address, so Vapi "
                "cannot match its inbound calls. Check the trunk's SIP domain.",
                provider=PROVIDER_LABEL,
            )
        gateways = [{"ip": outbound_host, "inboundEnabled": False}] + [
            {"ip": address, "inboundEnabled": True} for address in inbound_ips
        ]
        await self._request("PATCH", f"/credential/{credential_id}", json={"gateways": gateways})

    @staticmethod
    def inbound_sip_destination(credential_id: str, phone_number: str) -> SipDestination:
        """Where a carrier must send calls for a number on a BYO trunk.

        Vapi matches an inbound call to a trunk by the *host* it was sent to:
        ``<credential_id>.sip.vapi.ai`` (documented under "SIP trunk", inbound).
        The bare regional host does not identify a trunk, and a call sent there
        is dropped before Vapi even creates a call record — found live as a
        ring that ends. The user part is the number as Vapi holds it. Vapi
        listens on 5060 for UDP and TCP (documented under "SIP networking").
        """
        return SipDestination(
            user=phone_number, host=f"{credential_id}.{settings.vapi_sip_host}", port=5060
        )

    async def set_number_server(self, number_id: str, *, url: str, secret: str) -> None:
        """Where Vapi reports calls on this number, and what it presents.

        Set on the number rather than the assistant, so every call on a number
        this platform connected reports here — inbound and outbound — without
        the organisation configuring anything in Vapi's dashboard. The secret
        travels as the ``x-vapi-secret`` header, which is what the webhook
        checks.
        """
        await self._request(
            "PATCH",
            f"/phone-number/{number_id}",
            json={"server": {"url": url, "headers": {"x-vapi-secret": secret}}},
        )

    async def set_number_assistant(self, number_id: str, assistant_id: Optional[str]) -> None:
        """Which assistant answers when this number is rung. None detaches."""
        await self._request(
            "PATCH", f"/phone-number/{number_id}", json={"assistantId": assistant_id}
        )

    async def register_number(
        self, phone_number: str, *, credential_id: str, name: Optional[str] = None
    ) -> str:
        """Attach a number this platform owns elsewhere to a Vapi trunk.

        Returns Vapi's ``phoneNumberId`` — what an outbound call is addressed
        by. One per number, so caller-ID rotation can choose between them.
        """
        payload = await self._request(
            "POST",
            "/phone-number",
            json={
                "provider": "byo-phone-number",
                "number": phone_number,
                "credentialId": credential_id,
                "name": (name or phone_number)[:100],
                # The number was bought from a real carrier and validated by
                # libphonenumber on the way in; Vapi's own E.164 check rejects
                # perfectly valid non-North-American formats.
                "numberE164CheckEnabled": False,
            },
        )
        number_id = (payload or {}).get("id")
        if not number_id:
            raise ProviderError(
                "Vapi accepted the number but returned no identifier.",
                provider=PROVIDER_LABEL,
                upstream=str(payload)[:500],
            )
        return str(number_id)

    async def unregister_number(self, number_id: str) -> bool:
        """Detach a number from Vapi. The number itself stays at the carrier.

        Deliberately not called ``release_number``: that name belongs to the
        NumberProvider contract and means "give the number back to the
        carrier". This only undoes the registration.
        """
        try:
            await self._request("DELETE", f"/phone-number/{number_id}")
            return True
        except ProviderError:
            # Already gone is the state we wanted.
            return False

    # -------------------------------------------------------------- webhooks
    def parse_webhook(self, payload: Mapping[str, Any]) -> Optional[CallSnapshot]:
        message = payload.get("message") if isinstance(payload.get("message"), dict) else None
        if message is None:
            return self._snapshot(payload) if payload.get("id") else None

        message_type = (message.get("type") or "").strip()
        call = message.get("call") if isinstance(message.get("call"), dict) else {}
        if message_type not in _CALL_MESSAGE_TYPES and not call.get("id"):
            return None

        merged: dict[str, Any] = dict(call)
        for key in (
            "endedReason",
            "status",
            "transcript",
            "summary",
            "recordingUrl",
            "stereoRecordingUrl",
        ):
            if message.get(key) and not merged.get(key):
                merged[key] = message[key]
        if isinstance(message.get("artifact"), dict):
            merged["artifact"] = {
                **(merged.get("artifact") if isinstance(merged.get("artifact"), dict) else {}),
                **message["artifact"],
            }
        if isinstance(message.get("analysis"), dict):
            merged["analysis"] = message["analysis"]
        if message.get("durationSeconds") is not None:
            merged["durationSeconds"] = message["durationSeconds"]
        if message.get("cost") is not None:
            merged["cost"] = message["cost"]

        if not merged.get("id"):
            return None
        return self._snapshot(merged)

    # ------------------------------------------------------------- mapping
    def _snapshot(self, payload: Mapping[str, Any]) -> CallSnapshot:
        artifact = payload.get("artifact") if isinstance(payload.get("artifact"), dict) else {}
        analysis = payload.get("analysis") if isinstance(payload.get("analysis"), dict) else {}
        started = _timestamp(payload.get("startedAt"))
        ended = _timestamp(payload.get("endedAt"))
        duration = payload.get("durationSeconds")
        if duration is None and started and ended:
            duration = int((ended - started).total_seconds())

        transcript = _text(payload.get("transcript")) or _text(artifact.get("transcript"))
        if not transcript:
            transcript = _transcript_from_messages(
                artifact.get("messages") or payload.get("messages")
            )

        return CallSnapshot(
            provider_call_id=str(payload.get("id") or ""),
            status=_status_from(payload.get("status"), payload.get("endedReason")),
            ended_reason=_text(payload.get("endedReason")),
            # Vapi reports no explicit answered flag; a start timestamp is the
            # closest real signal, and the shared classifier uses it only to
            # demote an over-confident reason code.
            answered=bool(started) if started or ended else None,
            started_at=started,
            answered_at=started,
            ended_at=ended,
            duration_seconds=int(duration) if duration is not None else None,
            recording_url=recording_url_from_call(payload),
            transcript=transcript,
            summary=_text(analysis.get("summary")) or _text(payload.get("summary")),
            sentiment_score=_sentiment_score(analysis),
            sentiment_label=_text(analysis.get("sentiment")),
            provider_cost=_number(payload.get("cost")),
            answers=_structured_answers(artifact),
            raw=dict(payload),
        )


# ----------------------------------------------------------------- helpers
def _status_from(value: Any, ended_reason: Any = None) -> CallStatus:
    status = (str(value or "")).strip().lower()
    if status in _STATUS:
        return _STATUS[status]
    if ended_reason:
        return CallStatus.COMPLETED
    return CallStatus.QUEUED


def _text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def recording_url_from_call(payload: Mapping[str, Any]) -> Optional[str]:
    """The provider's recording reference. A browser cannot play it.

    Current reports put the file under ``artifact.recording``. The older flat
    URL fields are still read so a report in the previous shape is kept.
    """
    if not isinstance(payload, Mapping):
        return None
    artifact = payload.get("artifact") if isinstance(payload.get("artifact"), dict) else {}
    recording = artifact.get("recording") if isinstance(artifact.get("recording"), dict) else {}
    mono = recording.get("mono") if isinstance(recording.get("mono"), dict) else {}
    return (
        _text(mono.get("combinedUrl"))
        or _text(recording.get("stereoUrl"))
        or _text(mono.get("assistantUrl"))
        or _text(mono.get("customerUrl"))
        or _text(payload.get("recordingUrl"))
        or _text(artifact.get("recordingUrl"))
        or _text(payload.get("stereoRecordingUrl"))
        or _text(artifact.get("stereoRecordingUrl"))
        or _text(recording.get("url"))
    )


async def _open_artifact(
    client: httpx.AsyncClient, url: str, api_key: str, range_header: Optional[str]
) -> httpx.Response:
    """GET one artifact. Follows a redirect without taking the API key along."""
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "*/*"}
    if range_header:
        headers["Range"] = range_header
    current = url
    for _ in range(3):
        upstream = await client.send(
            client.build_request("GET", current, headers=headers), stream=True
        )
        if upstream.status_code not in {301, 302, 303, 307, 308}:
            return upstream
        location = upstream.headers.get("location")
        await upstream.aclose()
        target = _redirect_target(current, location)
        if target is None:
            raise ProviderError(
                "The voice provider returned a recording link that cannot be used.",
                provider=PROVIDER_LABEL,
            )
        current = target
        if httpx.URL(current).host != httpx.URL(BASE_URL).host:
            headers.pop("Authorization", None)
    raise ProviderError(
        "The voice provider returned a recording link that cannot be used.",
        provider=PROVIDER_LABEL,
    )


def _redirect_target(current: str, location: Optional[str]) -> Optional[str]:
    if not location:
        return None
    try:
        target = httpx.URL(current).join(location)
    except httpx.InvalidURL:
        return None
    if target.scheme != "https" or not target.host or not _host_is_public(target.host):
        return None
    return str(target)


def _host_is_public(host: str) -> bool:
    name = host.strip().rstrip(".").lower()
    if not name or name == "localhost" or name.endswith(".local") or name.endswith(".internal"):
        return False
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return True
    return bool(address.is_global)


def _number(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _timestamp(value: Any) -> Optional[datetime]:
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _sentiment_score(analysis: Mapping[str, Any]) -> Optional[float]:
    """Only a number the provider actually supplied.

    Nothing here infers sentiment locally: the softphone previously displayed a
    hardcoded "Positive (0.88)" on every call, and an invented score is worse
    than none.
    """
    for key in ("sentimentScore", "sentiment_score"):
        score = _number(analysis.get(key))
        if score is not None:
            return score
    return None


def _transcript_from_messages(messages: Any) -> Optional[str]:
    if not isinstance(messages, list):
        return None
    lines: list[str] = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = (item.get("role") or "").strip().lower()
        if role in {"system", "tool", "function", "tool_calls", "tool_call_result"}:
            continue
        content = item.get("message") or item.get("content") or item.get("transcript")
        if isinstance(content, list):
            content = " ".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        text = _text(content)
        if not text:
            continue
        speaker = "Assistant" if role in {"bot", "assistant"} else "Caller"
        lines.append(f"{speaker}: {text}")
    return "\n".join(lines) or None


#: Vapi's own names for how a hand-off is performed.
_BLIND = "blind-transfer"
_WARM = "warm-transfer-say-summary"


def _handoff_tool_payload(handoff: HandoffSpec) -> dict[str, Any]:
    """The transferCall tool body for a set of destinations.

    ``description`` on each destination is what the model chooses by — it is
    the operator's sentence, verbatim. A warm destination asks Vapi to speak a
    summary of the conversation to the person answering before the caller is
    connected; a plain one connects immediately.
    """
    destinations: list[dict[str, Any]] = []
    for item in handoff.destinations:
        entry: dict[str, Any] = {
            "type": "sip" if item.is_sip else "number",
            "description": f"{item.label}: {item.description}"[:500],
            "message": (item.message or f"One moment, I'll put you through to {item.label}.")[:300],
            "transferPlan": {"mode": _WARM if item.warm else _BLIND},
        }
        if item.is_sip:
            entry["sipUri"] = item.target
        else:
            entry["number"] = item.target
        if item.warm:
            entry["transferPlan"]["summaryPlan"] = {"enabled": True}
        destinations.append(entry)
    return {
        "destinations": destinations,
        "function": {
            "name": "hand_off_to_person",
            "description": (
                "Hand the call to a person when the caller needs one. Choose the "
                "destination whose description matches what the caller needs."
            ),
        },
        "messages": [
            {"type": "request-failed", "content": "I wasn't able to connect you just now."}
        ],
    }


def assistant_payload(
    *,
    name: str,
    system_prompt: str,
    first_message: Optional[str],
    voice: Optional[VoiceSpec],
    tool_ids: list[str],
    structured_output_ids: list[str],
    server_url: Optional[str],
    server_secret: Optional[str],
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """A platform-managed assistant's complete definition.

    Complete on purpose: Vapi's PATCH replaces nested objects rather than
    merging them, and the portal is the source of truth, so every save states
    the whole assistant.
    """
    body: dict[str, Any] = {
        "name": name[:40],
        "model": {
            "provider": settings.vapi_assistant_model_provider,
            "model": settings.vapi_assistant_model,
            "messages": [{"role": "system", "content": system_prompt}],
            "toolIds": tool_ids,
        },
        "firstMessageMode": (
            "assistant-speaks-first" if first_message else "assistant-speaks-first-with-model-generated-message"
        ),
        "artifactPlan": {"structuredOutputIds": structured_output_ids},
        "serverMessages": ["end-of-call-report", "status-update", "transfer-update"],
        "metadata": dict(metadata),
        **_call_behavior(),
    }
    if first_message:
        body["firstMessage"] = first_message
    if (voice_body := _voice_override(voice)) is not None:
        body["voice"] = voice_body
    if server_url:
        body["server"] = {"url": server_url, "headers": {"x-vapi-secret": server_secret or ""}}
    return body


def _structured_answers(artifact: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """What the assistant's structured output captured, or None.

    ``artifact.structuredOutputs`` is keyed by output id, each with a
    ``result``. The platform attaches one output per assistant; any others
    attached inside Vapi are merged rather than guessed between.
    """
    outputs = artifact.get("structuredOutputs") if isinstance(artifact.get("structuredOutputs"), Mapping) else {}
    merged: dict[str, Any] = {}
    for output in outputs.values():
        result = output.get("result") if isinstance(output, Mapping) else None
        if isinstance(result, Mapping):
            merged.update(result)
    return merged or None


def _call_behavior() -> dict[str, Any]:
    """How a call waits, checks in, and ends. Read from deployment settings."""
    body: dict[str, Any] = {}
    if settings.vapi_silence_timeout_seconds > 0:
        body["silenceTimeoutSeconds"] = settings.vapi_silence_timeout_seconds
    if settings.vapi_max_duration_seconds > 0:
        body["maxDurationSeconds"] = settings.vapi_max_duration_seconds
    phrases = [part.strip() for part in settings.vapi_end_call_phrases.split(",") if part.strip()]
    if phrases:
        body["endCallPhrases"] = phrases
    if settings.vapi_idle_prompt.strip() and settings.vapi_idle_prompt_seconds >= 2:
        body["hooks"] = [
            {
                "on": "customer.speech.timeout",
                "options": {
                    "timeoutSeconds": settings.vapi_idle_prompt_seconds,
                    "triggerMaxCount": settings.vapi_idle_prompt_repeats,
                    "triggerResetMode": "onUserSpeech",
                },
                "do": [{"type": "say", "exact": settings.vapi_idle_prompt.strip()}],
            }
        ]
    if settings.vapi_interruption_words > 0:
        body["stopSpeakingPlan"] = {"numWords": settings.vapi_interruption_words}
    endpointing = settings.vapi_endpointing.strip().lower()
    if endpointing in {"livekit", "vapi"}:
        body["startSpeakingPlan"] = {"smartEndpointingPlan": {"provider": endpointing}}
    return body


def _voice_override(voice: Optional[VoiceSpec]) -> Optional[dict[str, Any]]:
    """Vapi's ElevenLabs voice object, or None to leave the assistant's own.

    Optional fields are omitted rather than sent as null: Vapi validates the
    override against its schema, and an explicit null is a value, not an
    absence, so sending one would override the assistant's setting with
    nothing.
    """
    if voice is None or not voice.voice_id:
        return None

    payload: dict[str, Any] = {"provider": "11labs", "voiceId": voice.voice_id}
    for key, value in (
        ("model", voice.model),
        ("stability", voice.stability),
        ("similarityBoost", voice.similarity_boost),
        ("style", voice.style),
        ("useSpeakerBoost", voice.speaker_boost),
    ):
        if value is not None:
            payload[key] = value
    return payload


def _readable_error(response: httpx.Response) -> str:
    """A message for the operator; the provider's raw body stays in the log."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        message = body.get("message") or body.get("error")
        if isinstance(message, list):
            message = "; ".join(str(part) for part in message)
        if isinstance(message, str) and message.strip():
            return f"The voice provider rejected the call: {message.strip()[:300]}"
    return "The voice provider rejected the call."

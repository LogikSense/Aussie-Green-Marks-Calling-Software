"""ElevenLabs voice catalogue.

ElevenLabs is not a fifth telephony provider here: it is the *voice* the agent
speaks with. Both engines this platform dials through already render speech
through ElevenLabs natively —

* Vapi accepts ``voice: {"provider": "11labs", "voiceId": ..., "model": ...}``
  on an assistant or a per-call override, and resolves any voice id in the
  account whose key is connected to it, cloned voices included;
* SignalWire's SWML accepts ``languages[].voice = "elevenlabs.<voice>:<model>"``
  but resolves **only** the voices in SignalWire's own catalogue, which are the
  ElevenLabs stock voices. A voice id belonging to a customer's own ElevenLabs
  account, including a clone, does not resolve there.

so this module's job is to answer "which voices may this organisation choose,
on this engine" with something real. It reads the live catalogue from the
ElevenLabs API rather than shipping a copied list that goes stale the first
time ElevenLabs adds a voice, and it reads the model list rather than assuming
which tuning parameters apply — ``can_use_style`` and ``can_use_speaker_boost``
are properties of the model, and the API states them.

The host is fixed in code, so requests do not go through
:mod:`app.core.http`: that module guards URLs a *tenant* chooses.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

import httpx

from app.core.errors import ProviderError, ProviderNotConfiguredError
from app.providers.base import ProviderCredentials

logger = logging.getLogger(__name__)

BASE_URL = "https://api.elevenlabs.io"
PROVIDER_LABEL = "ElevenLabs"

#: Largest page the voices endpoint accepts. Paging at the maximum keeps the
#: number of upstream round trips down when a catalogue is walked in full.
MAX_PAGE_SIZE = 100
#: Ceiling on a full walk, so a very large voice library cannot turn one API
#: request of ours into an unbounded number of theirs.
MAX_PAGES = 20

#: ElevenLabs' own term for a voice it publishes itself, as opposed to one an
#: account cloned or designed. This is the distinction SignalWire's catalogue
#: follows, so it is the distinction the engine capability check uses.
STOCK_CATEGORIES = ("premade",)


@dataclass(frozen=True)
class Voice:
    """One selectable voice, reduced to what a picker and an adapter need."""

    voice_id: str
    name: str
    category: str
    description: Optional[str] = None
    preview_url: Optional[str] = None
    #: ElevenLabs' free-form descriptors — accent, age, gender, use case. Kept
    #: as given rather than mapped onto an enum of ours, because the set is
    #: theirs to change and a fixed mapping would silently drop new values.
    labels: Mapping[str, str] = field(default_factory=dict)
    #: Language codes the voice has been verified against, where stated.
    languages: tuple[str, ...] = ()

    @property
    def is_stock(self) -> bool:
        """True for a voice ElevenLabs publishes, false for a cloned or
        designed voice belonging to this account."""
        return self.category in STOCK_CATEGORIES


@dataclass(frozen=True)
class VoiceModel:
    """A TTS model, with the tuning parameters it actually supports."""

    model_id: str
    name: str
    description: Optional[str] = None
    can_use_style: bool = False
    can_use_speaker_boost: bool = False
    #: (code, display name) pairs, straight from the API.
    languages: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class VoicePage:
    voices: tuple[Voice, ...]
    next_page_token: Optional[str]
    has_more: bool
    total_count: Optional[int]


class ElevenLabsClient:
    """Read-only client for the voice and model catalogues.

    Nothing here places a call or synthesises audio: the engines do that with
    their own ElevenLabs relationship. This exists so an operator picks a voice
    from the real library instead of pasting an opaque id.
    """

    def __init__(self, credentials: ProviderCredentials, *, timeout: float = 20.0):
        if not credentials.api_key:
            raise ProviderNotConfiguredError(
                "No ElevenLabs API key is configured. Add one under Settings to "
                "browse voices.",
                provider=PROVIDER_LABEL,
            )
        self._api_key = credentials.api_key
        self._tenant_owned = credentials.tenant_owned
        self._timeout = timeout

    # ------------------------------------------------------------- transport
    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.request(
                    method,
                    f"{BASE_URL}{path}",
                    headers={"xi-api-key": self._api_key, "Accept": "application/json"},
                    **kwargs,
                )
        except httpx.HTTPError as exc:
            raise ProviderError(
                "Could not reach ElevenLabs. Try again shortly.",
                provider=PROVIDER_LABEL,
                upstream=str(exc),
            ) from exc

        if response.status_code in (401, 403):
            raise ProviderError(
                "The ElevenLabs API key was rejected. Check it under Settings."
                if self._tenant_owned
                else "The platform's ElevenLabs API key was rejected. An "
                "administrator must check ELEVENLABS_API_KEY.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if response.status_code == 404:
            raise ProviderError(
                "ElevenLabs does not recognise that voice.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if response.status_code == 429:
            raise ProviderError(
                "ElevenLabs is rate limiting this account. Try again shortly.",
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
                "ElevenLabs returned a response that could not be read.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            ) from exc

    # -------------------------------------------------------------- voices
    async def list_voices(
        self,
        *,
        search: Optional[str] = None,
        category: Optional[str] = None,
        page_size: int = 30,
        page_token: Optional[str] = None,
    ) -> VoicePage:
        """One page of the catalogue.

        Pagination is the API's own cursor rather than an offset: ElevenLabs
        documents ``next_page_token`` as the reliable form, and an offset over a
        library that is being edited skips and repeats entries.
        """
        params: dict[str, Any] = {"page_size": max(1, min(page_size, MAX_PAGE_SIZE))}
        if search and search.strip():
            params["search"] = search.strip()
        if category:
            params["category"] = category
        if page_token:
            params["next_page_token"] = page_token

        payload = await self._request("GET", "/v2/voices", params=params)
        entries = payload.get("voices") if isinstance(payload, Mapping) else None
        return VoicePage(
            voices=tuple(
                _voice(entry) for entry in (entries or []) if isinstance(entry, Mapping)
            ),
            next_page_token=payload.get("next_page_token") if isinstance(payload, Mapping) else None,
            has_more=bool(payload.get("has_more")) if isinstance(payload, Mapping) else False,
            total_count=payload.get("total_count") if isinstance(payload, Mapping) else None,
        )

    async def iter_all_voices(self, *, category: Optional[str] = None) -> list[Voice]:
        """The whole catalogue, followed to the end of the cursor.

        Used where a selection has to be *checked* rather than browsed, so the
        answer cannot depend on which page the voice happened to fall on.
        """
        collected: list[Voice] = []
        token: Optional[str] = None
        for _ in range(MAX_PAGES):
            page = await self.list_voices(
                category=category, page_size=MAX_PAGE_SIZE, page_token=token
            )
            collected.extend(page.voices)
            if not page.has_more or not page.next_page_token:
                break
            token = page.next_page_token
        else:
            logger.warning(
                "elevenlabs_catalogue_truncated pages=%s collected=%s",
                MAX_PAGES,
                len(collected),
            )
        return collected

    async def get_voice(self, voice_id: str) -> Voice:
        payload = await self._request("GET", f"/v1/voices/{voice_id}")
        if not isinstance(payload, Mapping) or not payload.get("voice_id"):
            raise ProviderError(
                "ElevenLabs does not recognise that voice.",
                provider=PROVIDER_LABEL,
                upstream=str(payload)[:500],
            )
        return _voice(payload)

    # -------------------------------------------------------------- models
    async def list_models(self) -> list[VoiceModel]:
        """Models that can speak, with the tuning each one supports.

        Filtered to ``can_do_text_to_speech`` because the same endpoint also
        lists voice-conversion models, which an agent cannot use.
        """
        payload = await self._request("GET", "/v1/models")
        entries = payload if isinstance(payload, list) else []
        return [
            _model(entry)
            for entry in entries
            if isinstance(entry, Mapping) and entry.get("can_do_text_to_speech")
        ]


# ------------------------------------------------------------------ parsing
def _voice(payload: Mapping[str, Any]) -> Voice:
    raw_labels = payload.get("labels")
    labels = raw_labels if isinstance(raw_labels, Mapping) else {}
    verified = payload.get("verified_languages")
    languages: list[str] = []
    if isinstance(verified, list):
        for entry in verified:
            code = entry.get("language") if isinstance(entry, Mapping) else None
            if code and code not in languages:
                languages.append(str(code))

    return Voice(
        voice_id=str(payload.get("voice_id") or ""),
        name=str(payload.get("name") or "").strip() or str(payload.get("voice_id") or ""),
        category=str(payload.get("category") or "").strip(),
        description=(payload.get("description") or None),
        preview_url=(payload.get("preview_url") or None),
        labels={str(key): str(value) for key, value in labels.items() if value},
        languages=tuple(languages),
    )


def _model(payload: Mapping[str, Any]) -> VoiceModel:
    languages = payload.get("languages")
    pairs: list[tuple[str, str]] = []
    if isinstance(languages, list):
        for entry in languages:
            if not isinstance(entry, Mapping):
                continue
            code = str(entry.get("language_id") or "").strip()
            if code:
                pairs.append((code, str(entry.get("name") or code).strip()))

    return VoiceModel(
        model_id=str(payload.get("model_id") or ""),
        name=str(payload.get("name") or "").strip() or str(payload.get("model_id") or ""),
        description=(payload.get("description") or None),
        can_use_style=bool(payload.get("can_use_style")),
        can_use_speaker_boost=bool(payload.get("can_use_speaker_boost")),
        languages=tuple(pairs),
    )


def _readable_error(response: httpx.Response) -> str:
    """ElevenLabs reports failures as ``{"detail": {"message": ...}}`` or a
    bare string; surface the sentence rather than the envelope."""
    try:
        body = response.json()
    except ValueError:
        return "ElevenLabs rejected the request."
    detail = body.get("detail") if isinstance(body, Mapping) else None
    if isinstance(detail, Mapping):
        message = detail.get("message") or detail.get("status")
        if isinstance(message, str) and message.strip():
            return f"ElevenLabs rejected the request: {message.strip()[:300]}"
    if isinstance(detail, str) and detail.strip():
        return f"ElevenLabs rejected the request: {detail.strip()[:300]}"
    return "ElevenLabs rejected the request."

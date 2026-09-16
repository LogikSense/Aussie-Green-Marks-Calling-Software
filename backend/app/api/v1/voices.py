"""The voice catalogue.

Picking how an agent sounds is a first-class part of building a campaign, so
the voices are read live from ElevenLabs rather than typed in as an opaque id.
Two things make this more than a proxy:

* the catalogue is narrowed to what the *chosen engine* can actually speak, so
  an operator is never offered a voice that would fail at dial time;
* the tuning controls follow the model, because ElevenLabs states per model
  whether style and speaker boost apply.

Read-only. Nothing here synthesises audio or spends an ElevenLabs quota beyond
listing; previews are played from ElevenLabs' own sample URLs by the browser.
"""
from __future__ import annotations

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Query

from app.core.deps import Scope
from app.models.enums import Provider
from app.schemas.models import (
    VoiceLanguageOut,
    VoiceModelOut,
    VoiceOut,
    VoicePageOut,
)
from app.services import voices as voice_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voices", tags=["voices"])


@router.get("", response_model=VoicePageOut)
async def list_voices(
    scope: Scope,
    provider: Annotated[
        Provider,
        Query(description="The voice engine the campaign will dial through."),
    ],
    search: Annotated[Optional[str], Query(max_length=128)] = None,
    page_size: Annotated[int, Query(ge=1, le=100)] = 30,
    page_token: Annotated[Optional[str], Query(max_length=4096)] = None,
) -> VoicePageOut:
    """Voices this organisation may use on this engine.

    Paged by ElevenLabs' own cursor rather than an offset: the catalogue is
    edited while it is being browsed, and an offset over a moving list both
    repeats and skips entries.
    """
    page, custom_ok = await voice_service.catalogue(
        scope.db,
        scope.tenant_id,
        provider=provider,
        search=search,
        page_size=page_size,
        page_token=page_token,
    )
    owner = voice_service.credentials(scope.db, scope.tenant_id)
    return VoicePageOut(
        voices=[
            VoiceOut(
                voice_id=voice.voice_id,
                name=voice.name,
                category=voice.category,
                description=voice.description,
                preview_url=voice.preview_url,
                labels=dict(voice.labels),
                languages=list(voice.languages),
                stock=voice.is_stock,
            )
            for voice in page.voices
        ],
        next_page_token=page.next_page_token,
        has_more=page.has_more,
        total_count=page.total_count,
        supports_custom_voices=custom_ok,
        credential_owner="tenant" if owner.tenant_owned else "platform",
    )


@router.get("/models", response_model=list[VoiceModelOut])
async def list_voice_models(scope: Scope) -> list[VoiceModelOut]:
    """Speech models available to this account, with the tuning each supports."""
    return [
        VoiceModelOut(
            model_id=model.model_id,
            name=model.name,
            description=model.description,
            can_use_style=model.can_use_style,
            can_use_speaker_boost=model.can_use_speaker_boost,
            languages=[
                VoiceLanguageOut(code=code, name=name) for code, name in model.languages
            ],
        )
        for model in await voice_service.models(scope.db, scope.tenant_id)
    ]

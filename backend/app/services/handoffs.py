"""Where an agent may hand a live call to a person, and whether an engine can.

The client's people sit on their own PBX. The AI qualifies the caller and, when
the conversation warrants it, hands the call to an extension or a queue there.
That destination is a product setting — an operator's decision, not a prompt
instruction — so it lives here in neutral terms and each engine renders it in
its own dialect: a ``transferCall`` tool on a Vapi assistant, SWAIG functions in
the SWML this platform composes for SignalWire.

Two rules the engines disagree on are declared by the adapters and read here,
never branched on by name:

* **Warm hand-offs.** Vapi can brief the receiving person before connecting
  the caller; SignalWire's inline transfer cannot. A warm destination on an
  engine that only blind-transfers is refused when it is saved, not silently
  downgraded on the call.
* **Where the destinations live.** An engine that hosts the agent needs the
  tool attached to that agent (see ``providers.vapi``); an engine that takes
  the whole agent inline per call needs nothing ahead of time.

Resolution is campaign → organisation → None, the same fallback as voices, so
a campaign with no hand-off configured anywhere is one whose agent cannot hand
off — which is the safe default, not an error.
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ValidationError
from app.models.calling import Campaign
from app.models.enums import Provider
from app.models.tenancy import TenantSettings
from app.providers.base import HandoffDestination, HandoffSpec
from app.providers.registry import VOICE_ENGINES, get_voice_provider
from app.schemas.models import HandoffSettings

logger = logging.getLogger(__name__)


def supports_warm_handoff(provider: Provider) -> bool:
    """Asked of the adapter class, so the answer cannot drift from the engine."""
    engine = VOICE_ENGINES.get(provider)
    if engine is None:
        raise ValidationError(f"{provider.value} cannot run an AI agent.")
    return bool(engine.supports_warm_handoff)


def validate(*, provider: Provider, choice: HandoffSettings) -> HandoffSettings:
    """Confirm every destination is something this engine can actually do."""
    if not supports_warm_handoff(provider):
        warm = [item.label for item in choice.destinations if item.warm]
        if warm:
            raise ValidationError(
                f"{provider.value} can only hand off without briefing the person "
                f"first. Make {', '.join(warm)} a plain hand-off, or run this "
                "campaign through Vapi for a warm one."
            )
    return choice


# ---------------------------------------------------------------- resolving
def _settings_row(db: Session, tenant_id: int) -> Optional[TenantSettings]:
    return db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()


def _spec(stored: Optional[dict]) -> Optional[HandoffSpec]:
    """Turn a stored document into a dial-time spec, or None.

    A malformed document is dropped with a log line rather than raised: it
    reached the database through a validated endpoint, so if it is wrong now
    the campaign should still dial — without a hand-off — instead of not at
    all.
    """
    if not stored:
        return None
    try:
        parsed = HandoffSettings.model_validate(stored)
    except Exception:
        logger.warning("handoff_settings_unreadable stored=%s", str(stored)[:200])
        return None
    return HandoffSpec(
        destinations=tuple(
            HandoffDestination(
                label=item.label,
                target=item.target,
                description=item.description,
                warm=item.warm,
                message=item.message,
            )
            for item in parsed.destinations
        )
    )


def resolve(db: Session, campaign: Campaign) -> Optional[HandoffSpec]:
    """The destinations this campaign's agent may hand to."""
    if campaign.handoff_settings:
        return _spec(campaign.handoff_settings)
    row = _settings_row(db, campaign.tenant_id)
    return _spec(row.handoff_settings) if row else None


def resolve_for_tenant(db: Session, tenant_id: int) -> Optional[HandoffSpec]:
    """The organisation default, for a call placed outside any campaign."""
    row = _settings_row(db, tenant_id)
    return _spec(row.handoff_settings) if row else None


# ------------------------------------------------------ engine-side sync
async def sync_engine(db: Session, campaign: Campaign) -> Optional[str]:
    """Bring the engine's view of this campaign's hand-off into line.

    An engine that hosts the agent (Vapi) needs the destinations attached to
    that assistant as a tool; an engine that takes the whole agent inline per
    call (SignalWire) needs nothing ahead of time and this returns None.

    The tool follows the settings it renders: a campaign with its own
    destinations gets its own tool, one inheriting the organisation default
    shares the organisation's. Cleared destinations detach the tool from the
    assistant but keep its id, so re-enabling updates one tool rather than
    minting another.
    """
    if campaign.provider is not Provider.VAPI:
        return None

    assistant_id = _assistant_for(db, campaign)
    if not assistant_id:
        return None

    engine = get_voice_provider(db, campaign.tenant_id, campaign.provider)

    # A campaign that no longer has destinations of its own must not leave its
    # own tool on the assistant: from here on it inherits the organisation's,
    # and two transfer tools would offer the model both sets at once.
    if campaign.handoff_settings is None and campaign.handoff_tool_id:
        await engine.detach_tool(assistant_id, campaign.handoff_tool_id)

    owner, field = tool_owner(db, campaign)
    spec = resolve(db, campaign)
    current: Optional[str] = getattr(owner, field) if owner is not None else None

    if spec is None or owner is None:
        if current:
            await engine.detach_tool(assistant_id, current)
        return current

    tool_id = await engine.ensure_handoff_tool(spec, tool_id=current)
    setattr(owner, field, tool_id)
    await engine.attach_tool(assistant_id, tool_id)
    db.flush()
    logger.info(
        "handoff_synced tenant_id=%s campaign_id=%s assistant=%s tool=%s",
        campaign.tenant_id,
        campaign.id,
        assistant_id,
        tool_id,
    )
    return tool_id


async def sync_engine_for_tenant(db: Session, tenant_id: int) -> int:
    """Re-sync every Vapi campaign that inherits the organisation default.

    Campaigns with their own destinations are untouched: the default did not
    change what they hand to.
    """
    campaigns = db.execute(
        select(Campaign).where(
            Campaign.tenant_id == tenant_id,
            Campaign.provider == Provider.VAPI,
            Campaign.handoff_settings.is_(None),
        )
    ).scalars().all()
    synced = 0
    for campaign in campaigns:
        if await sync_engine(db, campaign) is not None:
            synced += 1
    return synced


def _assistant_for(db: Session, campaign: Campaign) -> Optional[str]:
    if campaign.voice_agent_id:
        return campaign.voice_agent_id.strip() or None
    row = _settings_row(db, campaign.tenant_id)
    return ((row.vapi_assistant_id or "").strip() or None) if row else None


def tool_owner(db: Session, campaign: Campaign) -> tuple[Optional[object], str]:
    """Which row's hand-off applies to this campaign, and its tool-id field.

    The engine-side tool follows the settings it renders: a campaign with its
    own destinations owns its own tool; one inheriting the organisation default
    shares the organisation's. Returned as (row, attribute) so the caller can
    read and write the id without knowing which table it is on. The row is
    None when there is nothing to inherit from.
    """
    if campaign.handoff_settings:
        return campaign, "handoff_tool_id"
    return _settings_row(db, campaign.tenant_id), "handoff_tool_id"

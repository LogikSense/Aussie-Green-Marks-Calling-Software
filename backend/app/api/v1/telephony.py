"""Browser softphone support."""
from __future__ import annotations

import logging

from fastapi import APIRouter

from app.core.config import settings
from app.core.deps import Scope
from app.core.errors import ProviderNotConfiguredError
from app.models.enums import NumberStatus
from app.models.telephony import PhoneNumber
from app.providers.twilio import issue_voice_token
from app.schemas.models import NumberOut, VoiceTokenOut
from app.services import supervision as supervision_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/telephony", tags=["telephony"])

TOKEN_TTL_SECONDS = 3600


@router.post("/token", response_model=VoiceTokenOut)
def voice_token(scope: Scope) -> VoiceTokenOut:
    """Mint a Voice SDK token for the signed-in agent.

    The identity is derived from the user id, not from a client-supplied name:
    the previous endpoint accepted whatever ``client_name`` the browser sent,
    so an agent could register as somebody else and receive their calls.
    """
    if not settings.twilio_voice_sdk_configured:
        raise ProviderNotConfiguredError(
            "The browser softphone is not configured on this server. An "
            "administrator must set the Twilio Voice SDK credentials.",
            provider="Twilio",
        )

    identity = supervision_service.agent_identity(scope.user)
    token = issue_voice_token(
        account_sid=settings.twilio_account_sid,
        api_key=settings.twilio_api_key,
        api_secret=settings.twilio_api_secret.get_secret_value(),
        twiml_app_sid=settings.twilio_twiml_app_sid,
        identity=identity,
        ttl_seconds=TOKEN_TTL_SECONDS,
    )
    return VoiceTokenOut(token=token, identity=identity, expires_in=TOKEN_TTL_SECONDS)


@router.get("/caller-ids", response_model=list[NumberOut])
def my_caller_ids(scope: Scope) -> list[NumberOut]:
    """Numbers this agent may call from.

    Their own assignments, plus any unassigned active number in the
    organisation. Scoped, so an agent is never offered another tenant's number.
    """
    rows = (
        scope.db.execute(
            scope.query(PhoneNumber)
            .where(
                PhoneNumber.status == NumberStatus.ACTIVE,
                PhoneNumber.is_spare.is_(False),
            )
            .order_by(PhoneNumber.id)
        )
        .scalars()
        .all()
    )
    mine = [row for row in rows if row.assigned_to_user_id == scope.user_id]
    unassigned = [row for row in rows if row.assigned_to_user_id is None]
    return [NumberOut.model_validate(row) for row in (mine + unassigned)]

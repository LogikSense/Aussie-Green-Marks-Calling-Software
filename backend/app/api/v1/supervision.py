"""Live call supervision, transfers and hold.

Every route here requires supervisor or above. The dashboard's live-call list
comes from the database and the carrier, not from a hardcoded array.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, status

from app.core.deps import Scope, SupervisorScope, require_self_or_role
from app.core.errors import ConflictError, ValidationError
from app.models.calling import Call
from app.models.enums import Role, SupervisorSessionStatus
from app.models.telephony import CallTransferLog, SupervisorSession
from app.models.tenancy import User
from app.schemas.common import Acknowledged
from app.schemas.models import (
    HoldRequest,
    LiveCallOut,
    SupervisionOut,
    SuperviseRequest,
    TransferRequest,
    WarmTransferActionRequest,
)
from app.services import supervision as supervision_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/supervision", tags=["supervision"])


@router.get("/live", response_model=list[LiveCallOut])
def live_calls(scope: SupervisorScope) -> list[LiveCallOut]:
    """Calls in progress right now for this organisation.

    Sentiment is included only when the voice provider reported one; it is
    never inferred locally, and is null far more often than not.
    """
    calls = supervision_service.live_calls(scope.db, tenant_id=scope.tenant_id)
    now = datetime.now(timezone.utc)

    return [
        LiveCallOut(
            call_id=call.id,
            provider_call_id=call.provider_call_id,
            agent_user_id=call.initiated_by_user_id,
            contact_id=call.customer_id,
            to_number=call.to_number,
            from_number=call.from_number,
            status=call.status,
            started_at=call.started_at,
            duration_seconds=(
                int((now - call.started_at).total_seconds()) if call.started_at else None
            ),
            campaign_id=call.campaign_id,
            sentiment_score=call.sentiment_score,
            sentiment_label=call.sentiment_label,
        )
        for call in calls
    ]


@router.get("/sessions", response_model=list[dict])
def active_sessions(scope: SupervisorScope) -> list[dict]:
    """Supervision sessions that are genuinely live.

    Only sessions the carrier confirmed. A failed attempt is recorded as failed
    and does not appear here, so the list cannot assert monitoring that did not
    happen.
    """
    rows = (
        scope.db.execute(
            scope.query(SupervisorSession).where(
                SupervisorSession.status == SupervisorSessionStatus.ACTIVE
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "session_id": row.id,
            "supervisor_user_id": row.supervisor_user_id,
            "agent_user_id": row.agent_user_id,
            "mode": row.mode.value,
            "conference": row.conference_name,
            "started_at": row.started_at.isoformat() if row.started_at else None,
        }
        for row in rows
    ]


@router.post("/start", response_model=SupervisionOut, status_code=status.HTTP_201_CREATED)
async def start_supervision(data: SuperviseRequest, scope: SupervisorScope) -> SupervisionOut:
    """Join a live call as a supervisor.

    ``listen`` joins muted, ``whisper`` joins muted while coaching the agent's
    leg, ``barge`` joins unmuted, and ``takeover`` replaces the agent. All four
    are real conference operations; two of them were previously empty
    ``pass`` branches.
    """
    call = scope.get(Call, data.call_id, label="Call")

    result = await supervision_service.start_supervision(
        scope.db, call=call, supervisor=scope.user, mode=data.mode
    )
    scope.commit()

    return SupervisionOut(
        session_id=result.session.id,
        mode=result.session.mode,
        status=result.session.status.value,
        conference=result.conference,
        supervisor_call_sid=result.supervisor_call_sid,
    )


@router.post("/{session_id}/end", response_model=Acknowledged)
async def end_supervision(session_id: int, scope: SupervisorScope) -> Acknowledged:
    session = scope.get(SupervisorSession, session_id, label="Supervision session")
    # A supervisor ends their own session; ending someone else's is an admin act.
    require_self_or_role(scope, session.supervisor_user_id, Role.ADMIN)

    await supervision_service.end_supervision(scope.db, session=session)
    scope.commit()
    return Acknowledged(message="Supervision ended.")


@router.post("/hold", response_model=Acknowledged)
async def set_hold(data: HoldRequest, scope: Scope) -> Acknowledged:
    """Place the caller on hold at the carrier, or take them off.

    A real carrier operation: the previous hold button only changed the colour
    of an icon, and the person on the call heard nothing change.
    """
    call = scope.get(Call, data.call_id, label="Call")
    await supervision_service.set_hold(scope.db, call=call, on_hold=data.on_hold)
    scope.commit()
    return Acknowledged(
        message="Caller placed on hold." if data.on_hold else "Caller taken off hold."
    )


# -------------------------------------------------------------------- transfer
@router.post("/transfer/blind", response_model=dict, status_code=status.HTTP_201_CREATED)
async def blind_transfer(data: TransferRequest, scope: Scope) -> dict:
    call = scope.get(Call, data.call_id, label="Call")
    target_user = (
        scope.get(User, data.target_user_id, label="Agent")
        if data.target_user_id is not None
        else None
    )

    record = await supervision_service.blind_transfer(
        scope.db,
        call=call,
        actor=scope.user,
        target_user=target_user,
        target_phone=data.target_phone,
        target_sip_uri=data.target_sip_uri,
        notes=data.notes,
    )
    scope.commit()
    return {"transfer_id": record.id, "status": record.status.value}


@router.post("/transfer/warm", response_model=dict, status_code=status.HTTP_201_CREATED)
async def warm_transfer(data: TransferRequest, scope: Scope) -> dict:
    if data.target_user_id is None and not data.target_sip_uri:
        raise ValidationError("A warm transfer needs a colleague or a SIP address to consult.")

    call = scope.get(Call, data.call_id, label="Call")
    target_user = (
        scope.get(User, data.target_user_id, label="Agent")
        if data.target_user_id is not None
        else None
    )

    record = await supervision_service.start_warm_transfer(
        scope.db,
        call=call,
        actor=scope.user,
        target_user=target_user,
        target_sip_uri=data.target_sip_uri,
        notes=data.notes,
    )
    scope.commit()
    return {
        "transfer_id": record.id,
        "status": record.status.value,
        "conference": record.conference_name,
    }


@router.post("/transfer/warm/complete", response_model=dict)
async def complete_warm_transfer(
    data: WarmTransferActionRequest, scope: Scope
) -> dict:
    record = scope.get(CallTransferLog, data.transfer_id, label="Transfer")
    call = scope.db.execute(
        scope.query(Call).where(Call.provider_call_id == record.provider_call_sid)
    ).scalar_one_or_none()
    if call is None:
        raise ConflictError("The original call is no longer available.")

    await supervision_service.complete_warm_transfer(
        scope.db, record=record, call=call, bridge=data.bridge
    )
    scope.commit()
    return {"transfer_id": record.id, "status": record.status.value}

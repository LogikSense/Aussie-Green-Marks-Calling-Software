"""Call processes: the AI calling processes an organisation sets up itself.

Everything about how an AI call runs — purpose, script, opening line, voice,
hand-offs and the answers to capture — is managed here. Saving a process keeps
its Vapi assistant in step, so nobody needs Vapi's dashboard.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, status
from sqlalchemy import select

from app.core.deps import Scope, SupervisorScope
from app.models.calling import CallProcess
from app.schemas.common import Acknowledged
from app.schemas.models import CallProcessIn, CallProcessOut, ProcessVariableOut
from app.services import carriers as carrier_service, processes as process_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/processes", tags=["processes"])


@router.get("", response_model=list[CallProcessOut])
async def list_processes(scope: Scope) -> list[CallProcessOut]:
    """Every process, for the processes screen and every process picker."""
    rows = scope.db.execute(scope.query(CallProcess).order_by(CallProcess.name)).scalars().all()
    return [await process_service.to_out(scope.db, row) for row in rows]


@router.get("/variables", response_model=list[ProcessVariableOut])
def list_variables(scope: Scope) -> list[ProcessVariableOut]:
    """The ``{{placeholders}}`` a script may use."""
    return process_service.available_variables(scope.db, scope.tenant_id)


@router.post("", response_model=CallProcessOut, status_code=status.HTTP_201_CREATED)
async def create_process(data: CallProcessIn, scope: SupervisorScope) -> CallProcessOut:
    fields = await process_service.validate(scope.db, scope.tenant_id, data)
    process_service.ensure_unique_name(scope.db, scope.tenant_id, fields["name"])
    process = CallProcess(tenant_id=scope.tenant_id, created_by_user_id=scope.user_id, **fields)
    scope.add(process)
    scope.db.flush()
    # Saved first: a Vapi failure must never lose what was written.
    scope.commit()
    await process_service.sync_to_vapi(scope.db, process)
    scope.commit()
    logger.info("process_created tenant_id=%s process_id=%s", scope.tenant_id, process.id)
    return await process_service.to_out(scope.db, process)


@router.get("/{process_id}", response_model=CallProcessOut)
async def get_process(process_id: int, scope: Scope) -> CallProcessOut:
    """One process, with a live check that nobody has changed it inside Vapi."""
    process = process_service.get(scope.db, scope.tenant_id, process_id)
    return await process_service.to_out(scope.db, process, check_drift=True)


@router.put("/{process_id}", response_model=CallProcessOut)
async def update_process(process_id: int, data: CallProcessIn, scope: SupervisorScope) -> CallProcessOut:
    process = process_service.get(scope.db, scope.tenant_id, process_id)
    fields = await process_service.validate(scope.db, scope.tenant_id, data)
    process_service.ensure_unique_name(scope.db, scope.tenant_id, fields["name"], exclude_id=process.id)
    for key, value in fields.items():
        setattr(process, key, value)
    scope.commit()
    await _sync_and_repoint(scope, process)
    logger.info("process_updated tenant_id=%s process_id=%s", scope.tenant_id, process.id)
    return await process_service.to_out(scope.db, process)


@router.post("/{process_id}/sync", response_model=CallProcessOut)
async def sync_process(process_id: int, scope: SupervisorScope) -> CallProcessOut:
    """Push the process to Vapi again: after a failure, or to undo an edit made in Vapi."""
    process = process_service.get(scope.db, scope.tenant_id, process_id)
    await _sync_and_repoint(scope, process)
    return await process_service.to_out(scope.db, process, check_drift=True)


@router.delete("/{process_id}", response_model=Acknowledged)
async def delete_process(process_id: int, scope: SupervisorScope) -> Acknowledged:
    process = process_service.get(scope.db, scope.tenant_id, process_id)
    process_service.ensure_unused(scope.db, process)
    await process_service.remove_from_vapi(scope.db, process)
    scope.db.delete(process)
    scope.commit()
    logger.info("process_deleted tenant_id=%s process_id=%s", scope.tenant_id, process_id)
    return Acknowledged(message=f"'{process.name}' deleted.")


async def _sync_and_repoint(scope: SupervisorScope, process: CallProcess) -> None:
    """Sync, and point inbound numbers at the assistant if it is a new one.

    The assistant id changes only when Vapi lost the old one and it was
    recreated; numbers answering with this process must then follow it.
    """
    before = process.vapi_assistant_id
    await process_service.sync_to_vapi(scope.db, process)
    scope.commit()
    if process.vapi_assistant_id and process.vapi_assistant_id != before:
        await carrier_service.repoint_inbound_assistants(scope.db, tenant_id=scope.tenant_id)
        scope.commit()

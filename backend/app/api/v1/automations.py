"""Rules an organisation writes: when an event happens, if conditions hold, do
one thing. Managed by administrators; readable by supervisors, whose campaigns
they act on."""
from __future__ import annotations

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select

from app.core.deps import AdminScope, SupervisorScope
from app.models.enums import AutomationRunOutcome, WebhookEvent
from app.models.tenancy import AutomationRule, AutomationRun
from app.schemas.common import Acknowledged, Page, PageParams
from app.schemas.models import (
    AutomationEventOut,
    AutomationRuleCreate,
    AutomationRuleOut,
    AutomationRuleUpdate,
    AutomationRunOut,
)
from app.services import automations as automation_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/automations", tags=["automations"])


@router.get("/events", response_model=list[AutomationEventOut])
def list_events(scope: SupervisorScope) -> list[AutomationEventOut]:
    """Every event a rule can start from, with its testable fields and the
    actions that make sense for it — read from the event schemas."""
    return [
        AutomationEventOut.model_validate(item)
        for item in automation_service.catalogue(scope.db, scope.tenant_id)
    ]


@router.get("", response_model=Page[AutomationRuleOut])
def list_rules(scope: SupervisorScope, params: Annotated[PageParams, Depends()]) -> Page[AutomationRuleOut]:
    query = scope.query(AutomationRule)
    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = scope.db.execute(
        query.order_by(AutomationRule.id.desc()).offset(params.offset).limit(params.limit)
    ).scalars().all()
    return Page.of([AutomationRuleOut.model_validate(row) for row in rows], total=total, params=params)


@router.post("", response_model=AutomationRuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(data: AutomationRuleCreate, scope: AdminScope) -> AutomationRuleOut:
    automation_service.enforce_limit(scope.db, scope.tenant_id)
    params = automation_service.validate_params(
        scope.db, tenant_id=scope.tenant_id, event=data.event, action=data.action, params=data.action_params
    )
    rule = AutomationRule(
        tenant_id=scope.tenant_id,
        name=data.name.strip(),
        enabled=data.enabled,
        event=data.event,
        conditions=[item.model_dump(exclude_none=True) for item in data.conditions],
        action=data.action,
        action_params=params,
        created_by_user_id=scope.user_id,
    )
    scope.add(rule)
    scope.commit()
    logger.info("automation_created tenant_id=%s rule_id=%s event=%s action=%s", scope.tenant_id, rule.id, rule.event.value, rule.action.value)
    return AutomationRuleOut.model_validate(rule)


@router.patch("/{rule_id}", response_model=AutomationRuleOut)
def update_rule(rule_id: int, data: AutomationRuleUpdate, scope: AdminScope) -> AutomationRuleOut:
    rule = scope.get(AutomationRule, rule_id, label="Rule")
    payload = data.model_dump(exclude_unset=True)

    event = data.event or rule.event
    action = data.action or rule.action
    # A change to the event or the action re-checks the params against both,
    # so a rule cannot be left pointing an action at an event that lacks what
    # it needs.
    if {"event", "action", "action_params"} & payload.keys():
        rule.action_params = automation_service.validate_params(
            scope.db, tenant_id=scope.tenant_id, event=event, action=action,
            params=payload.get("action_params", rule.action_params),
        )
        payload.pop("action_params", None)
    if "conditions" in payload:
        rule.conditions = [item.model_dump(exclude_none=True) for item in data.conditions]
        payload.pop("conditions")
    for field, value in payload.items():
        if value is not None:
            setattr(rule, field, value.strip() if field == "name" else value)
    scope.commit()
    return AutomationRuleOut.model_validate(rule)


@router.delete("/{rule_id}", response_model=Acknowledged)
def delete_rule(rule_id: int, scope: AdminScope) -> Acknowledged:
    rule = scope.get(AutomationRule, rule_id, label="Rule")
    scope.db.delete(rule)
    scope.commit()
    return Acknowledged(message="Rule removed.")


@router.get("/runs", response_model=Page[AutomationRunOut])
def list_runs(
    scope: SupervisorScope,
    params: Annotated[PageParams, Depends()],
    rule_id: Optional[int] = None,
    outcome: Optional[AutomationRunOutcome] = None,
) -> Page[AutomationRunOut]:
    """What each rule did with each event it was offered — the answer to "why
    didn't my rule fire?"."""
    query = scope.query(AutomationRun)
    if rule_id is not None:
        query = query.where(AutomationRun.rule_id == rule_id)
    if outcome is not None:
        query = query.where(AutomationRun.outcome == outcome)
    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = scope.db.execute(
        query.order_by(AutomationRun.created_at.desc(), AutomationRun.id.desc())
        .offset(params.offset).limit(params.limit)
    ).scalars().all()
    return Page.of([AutomationRunOut.model_validate(row) for row in rows], total=total, params=params)

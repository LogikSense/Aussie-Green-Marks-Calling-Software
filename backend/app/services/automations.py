"""Rules: when an event happens, if conditions hold, do one thing.

Evaluated inside the transaction that produced the event, by
:func:`app.services.events.emit`, for every enabled rule on that event. Each
rule is isolated: a rule that fails writes a failed run and the event — and
the business operation that raised it — carry on. Nothing a rule does raises
another event, so a rule cannot trigger a rule.

The fields a rule may test are read from the event's data schema, not listed
here; an event whose payload grows offers its new fields to the rule editor
without this module changing.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, get_args, get_origin

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import ValidationError
from app.models.calling import Campaign
from app.models.crm import Customer
from app.models.enums import (
    AutomationAction,
    AutomationRunOutcome,
    CampaignStatus,
    SuppressionReason,
    WebhookEvent,
)
from app.models.tenancy import AutomationRule, AutomationRun
from app.schemas.models import RuleCondition
from app.services import campaign_leads, contacts as contact_service

logger = logging.getLogger(__name__)

#: Actions that act on a contact need an event that names one.
CONTACT_ACTIONS = (
    AutomationAction.ADD_TO_CAMPAIGN,
    AutomationAction.SET_CONTACT_STATUS,
    AutomationAction.ADD_TO_DO_NOT_CALL,
)


# ------------------------------------------------------------- the catalogue
def _field_type(annotation: Any) -> str:
    origin = get_origin(annotation)
    if origin is not None:
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return _field_type(args[0])
        return "any"
    if isinstance(annotation, type):
        if issubclass(annotation, bool):
            return "boolean"
        if issubclass(annotation, (int, float)):
            return "number"
        if issubclass(annotation, str):
            return "string"
        if issubclass(annotation, BaseModel):
            return "object"
    name = getattr(annotation, "__name__", str(annotation))
    return "enum" if "Enum" in name or name.isupper() else "string" if name in ("str",) else "any"


def fields_for(schema: type[BaseModel], *, prefix: str = "", depth: int = 0) -> list[dict]:
    """Every testable path in a schema, with a coarse type, one level deep."""
    out: list[dict] = []
    for name, info in schema.model_fields.items():
        # Rules address the payload as sent, which uses serialisation aliases.
        key = info.alias or name
        annotation = info.annotation
        kind = _field_type(annotation)
        inner = None
        origin = get_origin(annotation)
        candidates = get_args(annotation) if origin is not None else (annotation,)
        for candidate in candidates:
            if isinstance(candidate, type) and issubclass(candidate, BaseModel):
                inner = candidate
        if inner is not None and depth < 1:
            out.extend(fields_for(inner, prefix=f"{prefix}{key}.", depth=depth + 1))
            continue
        out.append({"path": f"{prefix}{key}", "type": kind})
    return out


#: How a call process's answer types read in the rules field list.
_ANSWER_FIELD_TYPES = {"yes_no": "boolean", "number": "number"}


def answer_fields(db: Session, tenant_id: int) -> list[dict]:
    """The answers this organisation's processes capture, as rule fields.

    A field of the same key in several processes is listed once: a rule on
    ``answers.promised_to_pay`` applies to whichever process captured it.
    """
    from app.models.calling import CallProcess

    seen: dict[str, dict] = {}
    for fields in db.execute(select(CallProcess.capture_fields).where(CallProcess.tenant_id == tenant_id)).scalars():
        for item in fields or []:
            path = f"answers.{item['key']}"
            seen.setdefault(path, {"path": path, "type": _ANSWER_FIELD_TYPES.get(item.get("type"), "string")})
    return sorted(seen.values(), key=lambda field: field["path"])


def catalogue(db: Optional[Session] = None, tenant_id: Optional[int] = None) -> list[dict]:
    """Every event, with the fields a rule may test and the actions that fit.

    With an organisation, a completed call also offers the answers its call
    processes capture, so a rule can act on what the customer said.
    """
    from app.services.events import EVENT_CONTACT_FIELD, EVENT_DATA_SCHEMAS, EVENT_DESCRIPTIONS

    answers = answer_fields(db, tenant_id) if db is not None and tenant_id is not None else []

    items = []
    for event in WebhookEvent:
        if event is WebhookEvent.WEBHOOK_TEST:
            continue
        schema = EVENT_DATA_SCHEMAS.get(event)
        actions = [AutomationAction.SEND_WEBHOOK]
        if EVENT_CONTACT_FIELD.get(event):
            actions = list(CONTACT_ACTIONS) + actions
        items.append(
            {
                "event": event,
                "description": EVENT_DESCRIPTIONS[event],
                "fields": (fields_for(schema) if schema else [])
                + (answers if event is WebhookEvent.CALL_COMPLETED else []),
                "actions": actions,
            }
        )
    return items


# -------------------------------------------------------------- conditions
def _lookup(data: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _comparable(value: Any) -> Any:
    """Enums arrive as their values; numbers as numbers. Strings compare
    case-insensitively because an operator typing "Voicemail" means voicemail."""
    if isinstance(value, str):
        return value.strip().lower()
    return value


def holds(condition: RuleCondition, data: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether one condition holds, and a sentence saying why not."""
    present, actual = _lookup(data, condition.field)
    op, expected = condition.op, condition.value

    if op == "exists":
        return (present and actual is not None), f"{condition.field} is absent"
    if op == "not_exists":
        return (not present or actual is None), f"{condition.field} is present"
    if not present or actual is None:
        return False, f"{condition.field} is absent"

    a = _comparable(actual)
    if op == "eq":
        return a == _comparable(expected), f"{condition.field} is {actual!r}, not {expected!r}"
    if op == "neq":
        return a != _comparable(expected), f"{condition.field} is {actual!r}"
    if op == "in":
        return a in [_comparable(v) for v in expected], f"{condition.field} is {actual!r}, not one of {expected!r}"
    if op == "not_in":
        return a not in [_comparable(v) for v in expected], f"{condition.field} is {actual!r}"
    if op == "contains":
        return (isinstance(a, str) and str(_comparable(expected)) in a) or (
            isinstance(actual, list) and expected in actual
        ), f"{condition.field} does not contain {expected!r}"
    try:
        number = float(actual)
        target = float(expected)
    except (TypeError, ValueError):
        return False, f"{condition.field} is not a number"
    comparisons = {"gt": number > target, "gte": number >= target, "lt": number < target, "lte": number <= target}
    return comparisons[op], f"{condition.field} is {actual!r}, not {op} {expected!r}"


def all_hold(conditions: list[RuleCondition], data: Mapping[str, Any]) -> tuple[bool, Optional[str]]:
    for condition in conditions:
        ok, why = holds(condition, data)
        if not ok:
            return False, why
    return True, None


# ------------------------------------------------------------------ actions
def validate_params(db: Session, *, tenant_id: int, event: WebhookEvent, action: AutomationAction, params: Mapping[str, Any]) -> dict:
    """Check a rule's action against what exists, when the rule is saved."""
    from app.services.events import EVENT_CONTACT_FIELD

    if action in CONTACT_ACTIONS and not EVENT_CONTACT_FIELD.get(event):
        raise ValidationError(f"{event.value} does not name a contact, so it cannot {action.value.replace('_', ' ')}.")

    if action is AutomationAction.ADD_TO_CAMPAIGN:
        campaign_id = params.get("campaign_id")
        campaign = db.get(Campaign, int(campaign_id)) if campaign_id is not None else None
        if campaign is None or campaign.tenant_id != tenant_id:
            raise ValidationError("Choose a campaign in your organisation to add contacts to.")
        if campaign.status is CampaignStatus.ARCHIVED:
            raise ValidationError("That campaign is archived.")
        return {"campaign_id": campaign.id}

    if action is AutomationAction.SET_CONTACT_STATUS:
        status = str(params.get("status") or "").strip()
        if not status or len(status) > 64:
            raise ValidationError("Give the status to set, up to 64 characters.")
        return {"status": status}

    if action is AutomationAction.ADD_TO_DO_NOT_CALL:
        reason = str(params.get("reason") or SuppressionReason.MANUAL.value)
        try:
            SuppressionReason(reason)
        except ValueError:
            raise ValidationError(f"Unknown reason {reason!r}.")
        return {"reason": reason}

    return {}


def _contact_for(db: Session, *, tenant_id: int, event: WebhookEvent, data: Mapping[str, Any]) -> Optional[Customer]:
    from app.services.events import EVENT_CONTACT_FIELD

    field = EVENT_CONTACT_FIELD.get(event)
    if not field:
        return None
    present, contact_id = _lookup(data, field)
    if not present or contact_id is None:
        return None
    customer = db.get(Customer, int(contact_id))
    return customer if customer is not None and customer.tenant_id == tenant_id else None


def apply(db: Session, *, rule: AutomationRule, data: Mapping[str, Any], delivery_hint: Any) -> str:
    """Perform the rule's action. Returns a sentence saying what was done."""
    if rule.action is AutomationAction.SEND_WEBHOOK:
        from app.services import events

        delivery = events.emit(db, tenant_id=rule.tenant_id, event=rule.event, data=data, force=True, evaluate_rules=False)
        return "Queued for the webhook." if delivery else "No webhook endpoint is configured."

    customer = _contact_for(db, tenant_id=rule.tenant_id, event=rule.event, data=data)
    if customer is None:
        raise ValidationError("The event named no contact in this organisation.")

    if rule.action is AutomationAction.ADD_TO_CAMPAIGN:
        campaign = db.get(Campaign, int(rule.action_params["campaign_id"]))
        if campaign is None or campaign.tenant_id != rule.tenant_id:
            raise ValidationError("The campaign no longer exists.")
        result = campaign_leads.add_contacts(db, campaign=campaign, customers=[customer])
        if result.added:
            return f"Added {customer.first_name} {customer.last_name}".strip() + f" to {campaign.name}."
        if result.already_present:
            return f"Already in {campaign.name}."
        return "Not added: the contact has no callable number."

    if rule.action is AutomationAction.SET_CONTACT_STATUS:
        status = rule.action_params["status"]
        previous = customer.status
        customer.status = status
        db.flush()
        return f"Status {previous!r} → {status!r}."

    if rule.action is AutomationAction.ADD_TO_DO_NOT_CALL:
        if not customer.phone_e164:
            raise ValidationError("The contact has no number to suppress.")
        contact_service.suppress(
            db,
            tenant_id=rule.tenant_id,
            phone=customer.phone_e164,
            reason=SuppressionReason(rule.action_params.get("reason", SuppressionReason.MANUAL.value)),
            note=f"By rule: {rule.name}",
        )
        return f"Added {customer.phone_e164} to the do-not-call list."

    raise ValidationError(f"Unknown action {rule.action.value}.")


# ---------------------------------------------------------------- evaluate
def evaluate(db: Session, *, tenant_id: int, event: WebhookEvent, event_id: str, data: Mapping[str, Any]) -> int:
    """Offer this event to every enabled rule for it. Returns how many applied."""
    rules = db.execute(
        select(AutomationRule).where(
            AutomationRule.tenant_id == tenant_id,
            AutomationRule.event == event,
            AutomationRule.enabled.is_(True),
        ).order_by(AutomationRule.id)
    ).scalars().all()

    applied = 0
    for rule in rules:
        conditions = [RuleCondition.model_validate(item) for item in (rule.conditions or [])]
        ok, why = all_hold(conditions, data)
        if not ok:
            _record(db, rule, event, event_id, AutomationRunOutcome.SKIPPED, why)
            continue
        try:
            with db.begin_nested():
                detail = apply(db, rule=rule, data=data, delivery_hint=None)
            _record(db, rule, event, event_id, AutomationRunOutcome.APPLIED, detail)
            applied += 1
        except Exception as exc:  # a rule must never take the operation down
            logger.warning("automation_failed rule_id=%s event=%s reason=%s", rule.id, event.value, exc)
            _record(db, rule, event, event_id, AutomationRunOutcome.FAILED, getattr(exc, "message", str(exc)))
    return applied


def _record(db: Session, rule: AutomationRule, event: WebhookEvent, event_id: str, outcome: AutomationRunOutcome, detail: Optional[str]) -> None:
    rule.last_run_at = datetime.now(timezone.utc)
    rule.run_count += 1
    db.add(
        AutomationRun(
            tenant_id=rule.tenant_id, rule_id=rule.id, event=event, event_id=event_id,
            outcome=outcome, detail=(detail or "")[:500] or None,
        )
    )
    db.flush()


def count_for(db: Session, tenant_id: int) -> int:
    from sqlalchemy import func

    return db.execute(
        select(func.count(AutomationRule.id)).where(AutomationRule.tenant_id == tenant_id)
    ).scalar_one()


def enforce_limit(db: Session, tenant_id: int) -> None:
    if count_for(db, tenant_id) >= settings.automation_max_rules_per_tenant:
        raise ValidationError(
            f"This organisation already has {settings.automation_max_rules_per_tenant} rules. "
            "Remove one before adding another."
        )

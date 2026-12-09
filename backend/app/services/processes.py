"""Call processes: AI calling processes the organisation sets up itself.

The client's requirement: once the system is built, a new AI calling process
— a script, a purpose, the answers it must collect — is set up from the
portal, with no development and no visit to the voice engine's dashboard.

A process is one definition used everywhere an AI agent speaks: campaigns,
single calls and inbound numbers. On Vapi it is mirrored as an assistant (and
a structured output for its answers) that the platform creates and keeps in
step on every save; on SignalWire it is sent inline with each call. Either
way the portal is the source of truth.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import ConflictError, NotFoundError, ProviderError, ValidationError
from app.models.calling import CallProcess, Campaign
from app.models.crm import Customer
from app.models.enums import Provider
from app.models.telephony import PhoneNumber
from app.models.tenancy import TenantSettings
from app.providers.base import AgentSpec
from app.providers.registry import configured_voice_providers, get_voice_provider, strictest_voice_engine
from app.schemas.models import CallProcessIn, CallProcessOut, CaptureFieldType, ProcessVariableOut
from app.services import handoffs as handoff_service, voices as voice_service
from app.services.contacts import attribute_key

logger = logging.getLogger(__name__)

#: Variables every call has, whatever the contact data holds. Attribute names
#: from imported columns are offered alongside these.
BUILT_IN_VARIABLES: tuple[tuple[str, str], ...] = (
    ("first_name", "The contact's first name."),
    ("last_name", "The contact's last name."),
    ("full_name", "The contact's full name."),
    ("phone", "The number being called."),
    ("phone_last_digits", "The last digits of the number being called."),
    ("email", "The contact's email address."),
    ("address", "The contact's address."),
    ("timezone", "The contact's time zone."),
    ("campaign_name", "The campaign the call belongs to, when it has one."),
)

#: How many contacts are read to list the imported column names a script may
#: use. A help list, not an inventory, so a bounded sample is enough.
ATTRIBUTE_SAMPLE = 500

# ------------------------------------------------------------------ lookup
def get(db: Session, tenant_id: int, process_id: int) -> CallProcess:
    process = db.get(CallProcess, process_id)
    if process is None or process.tenant_id != tenant_id:
        raise NotFoundError("Call process")
    return process


def default_for(db: Session, tenant_id: int) -> Optional[CallProcess]:
    row = db.execute(select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)).scalar_one_or_none()
    if row is None or row.default_process_id is None:
        return None
    return db.get(CallProcess, row.default_process_id)


# -------------------------------------------------------------- validation
async def validate(db: Session, tenant_id: int, data: CallProcessIn) -> dict[str, Any]:
    """The stored form of a process, checked against what will run it.

    A process can run on any engine the organisation has, so its voice and
    hand-offs are checked against the least capable of them, the same rule the
    organisation default follows.
    """
    engine = strictest_voice_engine(db, tenant_id)
    voice = None
    if data.voice_settings is not None:
        await voice_service.validate(db, tenant_id, provider=engine, choice=data.voice_settings)
        voice = data.voice_settings.model_dump(exclude_none=True)
    handoff = None
    if data.handoff_settings is not None:
        handoff = handoff_service.validate(provider=engine, choice=data.handoff_settings).model_dump(
            exclude_none=True
        )
    return {
        "name": data.name.strip(),
        "purpose": (data.purpose or "").strip() or None,
        "script": data.script.strip(),
        "first_message": (data.first_message or "").strip() or None,
        "voice_settings": voice,
        "handoff_settings": handoff,
        "capture_fields": [field.model_dump(mode="json") for field in data.capture_fields],
    }


def ensure_unique_name(db: Session, tenant_id: int, name: str, *, exclude_id: Optional[int] = None) -> None:
    query = select(CallProcess.id).where(CallProcess.tenant_id == tenant_id, CallProcess.name == name)
    if exclude_id is not None:
        query = query.where(CallProcess.id != exclude_id)
    if db.execute(query).first() is not None:
        raise ConflictError("A call process with that name already exists.")


# --------------------------------------------------------------- the agent
def system_prompt(process: CallProcess) -> str:
    """What the agent is told: the purpose as its goal, then the script."""
    if process.purpose:
        return f"Purpose of this call: {process.purpose}\n\n{process.script}"
    return process.script


def agent_for(db: Session, process: CallProcess) -> AgentSpec:
    """The agent a call runs when it uses this process."""
    return AgentSpec(
        agent_id=process.vapi_assistant_id,
        prompt=system_prompt(process),
        first_message=process.first_message,
        voice=voice_service._spec(process.voice_settings),
        handoff=handoff_service._spec(process.handoff_settings),
        capture=tuple(process.capture_fields or ()),
        process_id=process.id,
    )


def resolve(
    db: Session,
    tenant_id: int,
    *,
    process_id: Optional[int] = None,
    fall_back_to_default: bool = True,
) -> Optional[CallProcess]:
    """The process a call should run: the one chosen, else the default."""
    if process_id is not None:
        return get(db, tenant_id, process_id)
    return default_for(db, tenant_id) if fall_back_to_default else None


def require_ready(process: CallProcess, engine: Provider) -> None:
    """Refuse to dial a process the engine cannot run yet, saying why."""
    if engine is Provider.VAPI and not process.vapi_assistant_id:
        raise ConflictError(
            f"'{process.name}' is not in Vapi yet"
            + (f": {process.vapi_sync_error}" if process.vapi_sync_error else ".")
            + " Open it under Call processes and press Sync to Vapi."
        )


# --------------------------------------------------------------- variables
def variable_name(raw: str) -> str:
    """An imported column name as a script placeholder: ``Due date`` → ``due_date``."""
    return attribute_key(raw)


def call_variables(customer: Optional[Customer], *, campaign: Optional[Campaign] = None) -> dict[str, str]:
    """Everything a script may say about the person being called.

    Imported columns come first so a built-in name always wins: a column that
    happens to be called "phone" cannot replace the number being dialled. The
    ``contact_*`` names are kept for scripts written before processes existed.
    """
    values: dict[str, str] = {}
    if customer is not None:
        for key, value in (customer.attributes or {}).items():
            name = variable_name(str(key))
            if name and value is not None and str(value).strip():
                values[name] = str(value)[:500]
        values.update(
            {
                "first_name": customer.first_name or "",
                "last_name": customer.last_name or "",
                "full_name": customer.full_name or "",
                "phone": customer.phone_e164 or "",
                "email": customer.email or "",
                "address": customer.address or "",
                "timezone": customer.timezone or "",
                "contact_first_name": customer.first_name or "",
                "contact_last_name": customer.last_name or "",
            }
        )
    if campaign is not None:
        values["campaign_name"] = campaign.name
    return _with_phone_details({key: value for key, value in values.items() if value != ""})


def variables_for_number(
    customer: Optional[Customer], number: Optional[str], *, campaign: Optional[Campaign] = None
) -> dict[str, str]:
    """The contact's details, with the number actually being dialled.

    A call placed by typing a number has no saved contact, so the dialled
    number is still what ``{{phone}}`` must be.
    """
    values = call_variables(customer, campaign=campaign)
    if number and not values.get("phone"):
        values["phone"] = number
        values = _with_phone_details(values)
    return values


def _with_phone_details(values: dict[str, str]) -> dict[str, str]:
    phone = values.get("phone") or ""
    last = _last_digits(phone, settings.phone_last_digit_count)
    if last:
        values["phone_last_digits"] = last
    else:
        values.pop("phone_last_digits", None)
    return values


def _last_digits(number: str, count: int) -> str:
    if count < 1:
        return ""
    digits = "".join(character for character in number if character.isdigit())
    return digits[-count:] if len(digits) >= count else ""


_PHONE_PLACEHOLDER = re.compile(r"\{\{\s*phone(?:_last_digits)?\s*\}\}")
_PHONE_KEYS = frozenset({"phone", "phone_last_digits"})
_PHONE_RULE = (
    "\n\nYou are not shown the customer's phone number. "
    "Ask them to say the digits. Do not speak any phone digits yourself, "
    "except to repeat unchanged the digits the customer has just said. "
    "Never invent a number or replace theirs with a different one."
)


def hide_phone_from_speech(
    prompt: Optional[str],
    first_message: Optional[str],
    variables: Optional[Mapping[str, str]],
) -> tuple[str, Optional[str], dict[str, str]]:
    """Keep the dialled number off the words the agent can say.

    The script may name ``{{phone}}`` so a person can see what it refers to.
    Giving the agent the digits makes it read them out, or invent others when
    the placeholder is empty. The number stays on the call. The agent is told
    only to ask, and to repeat exactly what the customer said.
    """
    spoken = {
        key: value
        for key, value in (variables or {}).items()
        if key not in _PHONE_KEYS
    }
    hidden_prompt = _PHONE_PLACEHOLDER.sub("the number on file", prompt or "")
    if prompt and _PHONE_PLACEHOLDER.search(prompt):
        hidden_prompt = hidden_prompt.rstrip() + _PHONE_RULE
    hidden_first = (
        _PHONE_PLACEHOLDER.sub("the number on file", first_message)
        if first_message
        else first_message
    )
    return hidden_prompt, hidden_first, spoken


def available_variables(db: Session, tenant_id: int) -> list[ProcessVariableOut]:
    """The placeholders a script can use, for the editor's help list."""
    seen = {name for name, _ in BUILT_IN_VARIABLES}
    out = [ProcessVariableOut(name=name, description=text) for name, text in BUILT_IN_VARIABLES]
    rows = db.execute(
        select(Customer.attributes)
        .where(Customer.tenant_id == tenant_id, Customer.attributes.isnot(None))
        .order_by(Customer.id.desc())
        .limit(ATTRIBUTE_SAMPLE)
    ).scalars()
    columns: set[str] = set()
    for attributes in rows:
        if isinstance(attributes, Mapping):
            columns.update(variable_name(str(key)) for key in attributes)
    for name in sorted(columns - seen - {""}):
        out.append(ProcessVariableOut(name=name, description="From your imported contact data."))
    return out


# ----------------------------------------------------------------- answers
def answer_schema(fields: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The process's answer fields as JSON Schema, for engines that take one."""
    properties: dict[str, Any] = {}
    for item in fields:
        kind = item.get("type")
        spec: dict[str, Any]
        if kind == CaptureFieldType.YES_NO.value:
            spec = {"type": "boolean"}
        elif kind == CaptureFieldType.NUMBER.value:
            spec = {"type": "number"}
        elif kind == CaptureFieldType.DATE.value:
            spec = {"type": "string", "format": "date"}
        elif kind == CaptureFieldType.CHOICE.value:
            spec = {"type": "string", "enum": list(item.get("options") or [])}
        else:
            spec = {"type": "string"}
        spec["description"] = " ".join(part for part in (item.get("label"), item.get("description")) if part)
        properties[item["key"]] = spec
    return {"type": "object", "properties": properties}


def normalise_answers(fields: Iterable[Mapping[str, Any]], raw: Optional[Mapping[str, Any]]) -> Optional[dict]:
    """What the engine captured, held to the process's own field types.

    Unknown keys are dropped and an answer of the wrong shape becomes null:
    rules, webhooks and reports read these values, and they must be able to
    trust that a yes/no is a boolean and a date is a date.
    """
    if not raw:
        return None
    answers: dict[str, Any] = {}
    for item in fields:
        key = item["key"]
        answers[key] = _coerce(item, raw.get(key))
    return answers if any(value is not None for value in answers.values()) else None


def _coerce(item: Mapping[str, Any], value: Any) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    kind = item.get("type")
    try:
        if kind == CaptureFieldType.YES_NO.value:
            if isinstance(value, bool):
                return value
            text = str(value).strip().lower()
            return True if text in ("yes", "true", "y", "1") else False if text in ("no", "false", "n", "0") else None
        if kind == CaptureFieldType.NUMBER.value:
            number = float(str(value).replace(",", "").replace("$", "").strip())
            return int(number) if number.is_integer() else number
        if kind == CaptureFieldType.DATE.value:
            return date.fromisoformat(str(value).strip()[:10]).isoformat()
        if kind == CaptureFieldType.CHOICE.value:
            options = {option.lower(): option for option in item.get("options") or []}
            return options.get(str(value).strip().lower())
    except (TypeError, ValueError):
        return None
    return str(value).strip()[:2000]


# -------------------------------------------------------------------- Vapi
def vapi_connected(db: Session, tenant_id: int) -> bool:
    return Provider.VAPI in configured_voice_providers(db, tenant_id)


async def sync_to_vapi(db: Session, process: CallProcess) -> bool:
    """Create or update the process's assistant in the organisation's Vapi.

    Never raises for a Vapi failure: the process is the organisation's work and
    is kept; the reason is stored for the screen, and Sync can be pressed again.
    Returns whether the assistant now matches the portal.
    """
    if not vapi_connected(db, process.tenant_id):
        return False
    from app.providers.vapi import assistant_payload
    from app.services.calls import callback_url
    from app.services.carriers import ensure_vapi_server_secret

    vapi = get_voice_provider(db, process.tenant_id, Provider.VAPI)
    try:
        handoff = handoff_service._spec(process.handoff_settings)
        if handoff is not None:
            process.vapi_handoff_tool_id = await vapi.ensure_handoff_tool(handoff, tool_id=process.vapi_handoff_tool_id)
        elif process.vapi_handoff_tool_id:
            await vapi.delete_tool(process.vapi_handoff_tool_id)
            process.vapi_handoff_tool_id = None

        if process.capture_fields:
            process.vapi_structured_output_id = await vapi.save_structured_output(
                name=process.name,
                description=process.purpose or f"Answers captured by {process.name}.",
                schema=answer_schema(process.capture_fields),
                output_id=process.vapi_structured_output_id,
            )
        elif process.vapi_structured_output_id:
            await vapi.delete_structured_output(process.vapi_structured_output_id)
            process.vapi_structured_output_id = None

        settings_row = db.execute(
            select(TenantSettings).where(TenantSettings.tenant_id == process.tenant_id)
        ).scalar_one()
        server_url = callback_url("/api/v1/webhooks/vapi/report")
        assistant = await vapi.save_assistant(
            assistant_payload(
                name=process.name,
                system_prompt=system_prompt(process),
                first_message=process.first_message,
                voice=voice_service._spec(process.voice_settings),
                tool_ids=[process.vapi_handoff_tool_id] if process.vapi_handoff_tool_id else [],
                structured_output_ids=[process.vapi_structured_output_id] if process.vapi_structured_output_id else [],
                server_url=server_url,
                server_secret=ensure_vapi_server_secret(db, settings_row) if server_url else None,
                metadata={"platform_process_id": process.id, "tenant_id": process.tenant_id},
            ),
            assistant_id=process.vapi_assistant_id,
        )
    except ProviderError as exc:
        process.vapi_sync_error = exc.message[:500]
        db.flush()
        logger.warning("process_vapi_sync_failed process_id=%s reason=%s", process.id, exc.message)
        return False

    process.vapi_assistant_id = str(assistant.get("id") or process.vapi_assistant_id)
    process.vapi_synced_at = _vapi_time(assistant.get("updatedAt")) or datetime.now(timezone.utc)
    process.vapi_sync_error = None
    db.flush()
    logger.info("process_vapi_synced process_id=%s assistant=%s", process.id, process.vapi_assistant_id)
    return True


async def vapi_status(db: Session, process: CallProcess, *, check_drift: bool) -> str:
    """Where the Vapi mirror stands, as the screen reports it."""
    if process.vapi_sync_error:
        return "error"
    if not process.vapi_assistant_id or not vapi_connected(db, process.tenant_id):
        return "not_synced"
    if check_drift and process.vapi_synced_at:
        try:
            assistant = await get_voice_provider(db, process.tenant_id, Provider.VAPI).fetch_assistant(
                process.vapi_assistant_id
            )
        except ProviderError:
            return "not_synced"
        updated = _vapi_time(assistant.get("updatedAt"))
        if updated and (updated - process.vapi_synced_at).total_seconds() > 1:
            return "changed_in_vapi"
    return "synced"


async def remove_from_vapi(db: Session, process: CallProcess) -> None:
    """Delete the process's assistant, answer output and hand-off tool."""
    if not vapi_connected(db, process.tenant_id):
        return
    vapi = get_voice_provider(db, process.tenant_id, Provider.VAPI)
    for remover, ident in (
        (vapi.delete_assistant, process.vapi_assistant_id),
        (vapi.delete_structured_output, process.vapi_structured_output_id),
        (vapi.delete_tool, process.vapi_handoff_tool_id),
    ):
        if ident:
            try:
                await remover(ident)
            except ProviderError as exc:
                logger.warning("process_vapi_remove_failed process_id=%s reason=%s", process.id, exc.message)


def _vapi_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# ------------------------------------------------------------------- usage
def usage(db: Session, process: CallProcess) -> tuple[int, int, bool]:
    """How many campaigns and numbers use it, and whether it is the default."""
    campaigns = db.execute(select(func.count(Campaign.id)).where(Campaign.process_id == process.id)).scalar_one()
    numbers = db.execute(select(func.count(PhoneNumber.id)).where(PhoneNumber.process_id == process.id)).scalar_one()
    default = default_for(db, process.tenant_id)
    return campaigns, numbers, bool(default and default.id == process.id)


def ensure_unused(db: Session, process: CallProcess) -> None:
    campaigns, numbers, is_default = usage(db, process)
    reasons = []
    if is_default:
        reasons.append("it is the default process")
    if campaigns:
        reasons.append(f"{campaigns} campaign{'s use' if campaigns != 1 else ' uses'} it")
    if numbers:
        reasons.append(f"{numbers} number{'s answer' if numbers != 1 else ' answers'} with it")
    if reasons:
        raise ConflictError(f"'{process.name}' cannot be deleted: " + "; ".join(reasons) + ".")


async def to_out(db: Session, process: CallProcess, *, check_drift: bool = False) -> CallProcessOut:
    campaigns, numbers, is_default = usage(db, process)
    out = CallProcessOut.model_validate(process)
    out.vapi_status = await vapi_status(db, process, check_drift=check_drift)
    out.campaign_count, out.number_count, out.is_default = campaigns, numbers, is_default
    return out

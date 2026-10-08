"""Contact import and maintenance.

Imports are the point where bad data enters a calling platform, so this module
is deliberately strict about what it accepts and explicit about what it
rejected. The previous importer accepted anything, stored the phone as free
text, and left the "format as E.164" problem to dial time, where it was solved
by prepending ``+1`` to ten-digit numbers.

Behaviour worth stating:

* Every row reports its own result. An import of 500 contacts with 12 bad
  numbers returns those 12 with the reason each failed, rather than a count.
* A contact whose number cannot be parsed is still stored, with
  ``phone_e164`` null. It is visible and fixable, and the dialer will not call
  it. Dropping it silently would be worse.
* Import is idempotent on ``(tenant, external_id)``: re-uploading the same file
  updates rather than duplicating.
"""
from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Mapping, Any, Iterable, Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy import func, literal, select, union_all
from sqlalchemy.orm import Session

from app.core.errors import ValidationError
from app.core.errors import PermissionDeniedError
from app.core.phone import normalise_phone
from app.models.calling import Call
from app.models.crm import Customer, CustomerNote, Suppression
from app.models.enums import Role, WebhookEvent
from app.models.telephony import CallTransferLog
from app.models.tenancy import User
from app.providers.outcomes import describe
from app.services import events
from app.models.enums import SuppressionReason
from app.models.telephony import PhoneNumber

logger = logging.getLogger(__name__)

MAX_IMPORT_ROWS = 50_000

#: Header aliases. Matching is exact against a normalised header rather than
#: the previous substring search, which mapped a column called "id" onto
#: "customerid" and a column called "name" onto three different fields.
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "external_id": ("externalid", "customerid", "customer id", "contactid", "id", "reference"),
    "first_name": ("firstname", "first name", "fname", "givenname", "given name"),
    "last_name": ("lastname", "last name", "lname", "surname", "familyname"),
    "phone": ("phone", "phonenumber", "phone number", "mobile", "mobilenumber", "cell", "telephone"),
    "email": ("email", "emailaddress", "email address"),
    "address": ("address", "streetaddress", "street address"),
    "timezone": ("timezone", "time zone", "tz"),
    "country": ("country", "countrycode", "country code", "region"),
}

REQUIRED_FIELDS = ("first_name", "phone")


@dataclass
class RowResult:
    row_number: int
    external_id: Optional[str] = None
    status: str = "imported"  # imported | updated | skipped
    error: Optional[str] = None


@dataclass
class ImportReport:
    imported: int = 0
    updated: int = 0
    skipped: int = 0
    unreachable: int = 0
    problems: list[RowResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.imported + self.updated + self.skipped

    def as_dict(self) -> dict:
        return {
            "imported": self.imported,
            "updated": self.updated,
            "skipped": self.skipped,
            "unreachable": self.unreachable,
            "total": self.total,
            "problems": [
                {
                    "row": problem.row_number,
                    "external_id": problem.external_id,
                    "error": problem.error,
                }
                for problem in self.problems[:200]
            ],
            "problems_truncated": max(0, len(self.problems) - 200),
        }


# ------------------------------------------------------------------- parsing
def _normalise_header(header: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (header or "").strip().lower())


_ATTRIBUTE_KEY = re.compile(r"[^a-z0-9_]+")


def attribute_key(header: str) -> str:
    """A column name as a stored contact detail and script placeholder:
    ``Due date`` becomes ``due_date``."""
    return _ATTRIBUTE_KEY.sub("_", (header or "").strip().lower()).strip("_")[:60]


def extra_details(row: Mapping[str, Any], mapping: Mapping[str, str]) -> dict[str, str]:
    """The columns of a row that are not one of the known fields.

    Kept rather than discarded: an amount owed or an installation date is
    exactly what a call script needs to say, and it can only be used if it was
    stored when the contact was imported.
    """
    mapped = set(mapping.values())
    extras: dict[str, str] = {}
    for header, value in row.items():
        if header in mapped or value is None:
            continue
        text = str(value).strip()
        key = attribute_key(str(header))
        if key and text:
            extras[key] = text[:500]
    return extras


def map_columns(headers: Sequence[str]) -> dict[str, str]:
    """Map a spreadsheet's headers onto known fields.

    Exact alias matching, first header wins. A file with both "phone" and
    "mobile" uses "phone" rather than silently preferring whichever came last.
    """
    mapping: dict[str, str] = {}
    normalised = {header: _normalise_header(header) for header in headers}
    for field_name, aliases in COLUMN_ALIASES.items():
        for header, cleaned in normalised.items():
            if cleaned in aliases and field_name not in mapping:
                mapping[field_name] = header
                break
    return mapping


def parse_csv(content: bytes) -> tuple[list[dict], dict[str, str]]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValidationError("The file has no header row.")
    return list(reader), map_columns(reader.fieldnames)


def parse_spreadsheet(content: bytes, filename: str) -> tuple[list[dict], dict[str, str]]:
    """Read CSV or Excel into rows plus a column mapping."""
    if filename.lower().endswith(".csv"):
        return parse_csv(content)

    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise ValidationError(
            "That file could not be read as a spreadsheet. Save it as .xlsx or .csv."
        ) from exc

    sheet = workbook.active
    rows = sheet.iter_rows(values_only=True)
    try:
        headers = [str(cell) if cell is not None else "" for cell in next(rows)]
    except StopIteration:
        raise ValidationError("The spreadsheet is empty.")

    records = []
    for values in rows:
        record = {
            headers[index]: values[index]
            for index in range(min(len(headers), len(values)))
        }
        if any(value not in (None, "") for value in record.values()):
            records.append(record)
    workbook.close()
    return records, map_columns(headers)


def _value(row: dict, mapping: dict[str, str], field_name: str) -> str:
    header = mapping.get(field_name)
    if header is None:
        return ""
    value = row.get(header)
    if value is None:
        return ""
    return str(value).strip()


# ------------------------------------------------------------- default region
def default_region_for_tenant(db: Session, tenant_id: int) -> Optional[str]:
    """Infer the country to assume for national-format numbers.

    Taken from the tenant's own caller-ID inventory: real evidence of where
    this organisation calls from. A tenant owning numbers in more than one
    country gets no default, and national-format rows are reported as needing a
    country rather than being assigned one at random.
    """
    countries = {
        country
        for (country,) in db.execute(
            select(PhoneNumber.country).where(
                PhoneNumber.tenant_id == tenant_id, PhoneNumber.country.is_not(None)
            ).distinct()
        ).all()
        if country
    }
    return next(iter(countries)) if len(countries) == 1 else None


# ------------------------------------------------------------------ importing
def import_rows(
    db: Session,
    *,
    tenant_id: int,
    rows: Iterable[dict],
    mapping: dict[str, str],
    default_region: Optional[str] = None,
    source: str = "import",
) -> ImportReport:
    """Upsert contacts, reporting every row that could not be used."""
    missing = [name for name in REQUIRED_FIELDS if name not in mapping]
    if missing:
        readable = {"first_name": "first name", "phone": "phone number"}
        raise ValidationError(
            "The file is missing a column for: "
            + ", ".join(readable.get(name, name) for name in missing)
            + ". Rename the column or add one."
        )

    report = ImportReport()
    region = default_region or default_region_for_tenant(db, tenant_id)
    seen_external_ids: set[str] = set()

    for index, row in enumerate(rows, start=2):  # row 1 is the header
        if report.total >= MAX_IMPORT_ROWS:
            report.problems.append(
                RowResult(
                    row_number=index,
                    status="skipped",
                    error=f"Import stopped at the {MAX_IMPORT_ROWS:,} row limit.",
                )
            )
            break

        first_name = _value(row, mapping, "first_name")
        phone_raw = _value(row, mapping, "phone")
        if not first_name and not phone_raw:
            continue  # a blank line, not an error

        external_id = _value(row, mapping, "external_id") or _synthetic_id(phone_raw, index)
        if external_id in seen_external_ids:
            report.skipped += 1
            report.problems.append(
                RowResult(
                    row_number=index,
                    external_id=external_id,
                    status="skipped",
                    error="Duplicate reference within this file.",
                )
            )
            continue
        seen_external_ids.add(external_id)

        if not first_name:
            report.skipped += 1
            report.problems.append(
                RowResult(
                    row_number=index,
                    external_id=external_id,
                    status="skipped",
                    error="No first name.",
                )
            )
            continue

        row_region = (_value(row, mapping, "country") or region or "").upper() or None
        parsed = normalise_phone(phone_raw, row_region)
        if not parsed.is_valid:
            report.unreachable += 1
            report.problems.append(
                RowResult(
                    row_number=index,
                    external_id=external_id,
                    status="imported",
                    error=parsed.error,
                )
            )

        existing = db.execute(
            select(Customer).where(
                Customer.tenant_id == tenant_id, Customer.external_id == external_id
            )
        ).scalar_one_or_none()

        if existing is None:
            db.add(
                Customer(
                    tenant_id=tenant_id,
                    external_id=external_id,
                    first_name=first_name[:255],
                    last_name=_value(row, mapping, "last_name")[:255],
                    phone_raw=phone_raw[:64],
                    phone_e164=parsed.e164,
                    phone_country=parsed.country,
                    phone_type=parsed.number_type,
                    email=_value(row, mapping, "email")[:255] or None,
                    address=_value(row, mapping, "address") or None,
                    timezone=_value(row, mapping, "timezone") or None,
                    attributes=extra_details(row, mapping) or None,
                    source=source,
                    status="new",
                )
            )
            report.imported += 1
        else:
            existing.first_name = first_name[:255]
            existing.last_name = _value(row, mapping, "last_name")[:255]
            existing.phone_raw = phone_raw[:64]
            existing.phone_e164 = parsed.e164
            existing.phone_country = parsed.country
            existing.phone_type = parsed.number_type
            existing.email = _value(row, mapping, "email")[:255] or existing.email
            existing.address = _value(row, mapping, "address") or existing.address
            existing.timezone = _value(row, mapping, "timezone") or existing.timezone
            if extras := extra_details(row, mapping):
                existing.attributes = {**(existing.attributes or {}), **extras}
            report.updated += 1

        # Flush periodically so a very large import does not accumulate the
        # whole batch in the session's identity map.
        if report.total % 500 == 0:
            db.flush()

    db.flush()
    return report


def _synthetic_id(phone: str, row_number: int) -> str:
    digits = "".join(character for character in phone if character.isdigit())
    return f"row-{row_number}-{digits[-9:]}" if digits else f"row-{row_number}"


# ---------------------------------------------------------------- suppression
def find_or_create_by_phone(db: Session, *, tenant_id: int, phone_e164: str) -> Customer:
    """The contact behind a number, created when the number is new to us.

    Used when someone rings in: an inbound call from an unknown number is
    still a customer interaction and must not vanish for want of a record.
    The synthetic reference marks the origin so an import that later carries
    the real record can be matched on the phone rather than duplicated.
    """
    existing = db.execute(
        select(Customer)
        .where(Customer.tenant_id == tenant_id, Customer.phone_e164 == phone_e164)
        .order_by(Customer.id)
    ).scalars().first()
    if existing is not None:
        return existing

    parsed = normalise_phone(phone_e164)
    customer = Customer(
        tenant_id=tenant_id,
        external_id=f"inbound-{phone_e164}",
        first_name="Unknown",
        last_name="caller",
        phone_raw=phone_e164,
        phone_e164=parsed.e164 or phone_e164,
        phone_country=parsed.country,
        phone_type=parsed.number_type,
        source="inbound",
        status="new",
    )
    db.add(customer)
    db.flush()
    from app.schemas.models import ContactOut

    events.emit(
        db, tenant_id=tenant_id, event=WebhookEvent.CONTACT_CREATED,
        data=events.as_json(ContactOut.model_validate(customer)),
    )
    return customer


# ---------------------------------------------------------------- notes
def add_note(db: Session, *, customer: Customer, author_user_id: int, body: str) -> CustomerNote:
    note = CustomerNote(
        tenant_id=customer.tenant_id,
        customer_id=customer.id,
        author_user_id=author_user_id,
        body=body,
    )
    db.add(note)
    db.flush()
    return note


def delete_note(db: Session, *, note: CustomerNote, actor: User) -> None:
    """A note is removed by whoever wrote it, or by an administrator."""
    if note.author_user_id != actor.id and actor.role is not Role.ADMIN:
        raise PermissionDeniedError("Only the author or an administrator can remove a note.")
    db.delete(note)
    db.flush()


# -------------------------------------------------------------- history
@dataclass(frozen=True)
class HistoryPage:
    items: list[dict]
    total: int


def history(
    db: Session, *, tenant_id: int, customer: Customer, limit: int, offset: int
) -> HistoryPage:
    """Everything that happened with this contact, newest first.

    Calls, hand-offs and notes come from three tables. They are paged as one
    list by a ``UNION ALL`` over (kind, id, at) — so the page is a page of the
    merged timeline, not three separately paged lists stitched in memory —
    and only the rows on the page are hydrated. Inbox conversations are not
    included: they live at Chatwoot and are fetched live, so they cannot be
    paged with stored rows without a store of our own.
    """
    call_rows = select(
        literal("call").label("kind"), Call.id.label("id"), Call.created_at.label("at")
    ).where(Call.tenant_id == tenant_id, Call.customer_id == customer.id)

    handoff_rows = (
        select(
            literal("handoff").label("kind"),
            CallTransferLog.id.label("id"),
            CallTransferLog.created_at.label("at"),
        )
        .join(Call, Call.provider_call_id == CallTransferLog.provider_call_sid)
        .where(
            CallTransferLog.tenant_id == tenant_id,
            Call.tenant_id == tenant_id,
            Call.customer_id == customer.id,
        )
    )

    note_rows = select(
        literal("note").label("kind"),
        CustomerNote.id.label("id"),
        CustomerNote.created_at.label("at"),
    ).where(CustomerNote.tenant_id == tenant_id, CustomerNote.customer_id == customer.id)

    timeline = union_all(call_rows, handoff_rows, note_rows).subquery("timeline")
    total = db.execute(select(func.count()).select_from(timeline)).scalar_one()
    page = db.execute(
        select(timeline.c.kind, timeline.c.id, timeline.c.at)
        .order_by(timeline.c.at.desc(), timeline.c.kind, timeline.c.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()

    ids: dict[str, list[int]] = {"call": [], "handoff": [], "note": []}
    for kind, row_id, _at in page:
        ids[kind].append(row_id)

    calls = {
        row.id: row
        for row in db.execute(select(Call).where(Call.id.in_(ids["call"]))).scalars()
    } if ids["call"] else {}
    handoffs = {
        row.id: row
        for row in db.execute(
            select(CallTransferLog).where(CallTransferLog.id.in_(ids["handoff"]))
        ).scalars()
    } if ids["handoff"] else {}
    notes = {
        row.id: row
        for row in db.execute(select(CustomerNote).where(CustomerNote.id.in_(ids["note"]))).scalars()
    } if ids["note"] else {}

    author_ids = {note.author_user_id for note in notes.values() if note.author_user_id}
    authors = {
        user.id: user.full_name or user.email
        for user in db.execute(select(User).where(User.id.in_(author_ids))).scalars()
    } if author_ids else {}

    items: list[dict] = []
    for kind, row_id, at in page:
        if kind == "call" and row_id in calls:
            call = calls[row_id]
            items.append(
                {
                    "kind": "call",
                    "at": at,
                    "call_id": call.id,
                    "direction": call.direction,
                    "outcome": call.outcome,
                    "outcome_label": describe(
                        call.provider_ended_reason, duration_seconds=call.duration_seconds
                    ) if call.outcome else None,
                    "status": call.status,
                    "duration_seconds": call.duration_seconds,
                    "has_recording": bool(call.recording_url),
                    "has_transcript": bool(call.transcript),
                    "summary": call.summary,
                }
            )
        elif kind == "handoff" and row_id in handoffs:
            transfer = handoffs[row_id]
            items.append(
                {
                    "kind": "handoff",
                    "at": at,
                    "transfer_type": transfer.transfer_type.value,
                    "transfer_target": transfer.to_sip_uri or transfer.to_phone_e164
                    or (f"user:{transfer.to_user_id}" if transfer.to_user_id else None),
                    "transfer_by_agent": transfer.from_user_id is None,
                }
            )
        elif kind == "note" and row_id in notes:
            note = notes[row_id]
            items.append(
                {
                    "kind": "note",
                    "at": at,
                    "note_id": note.id,
                    "body": note.body,
                    "author_name": authors.get(note.author_user_id),
                }
            )
    return HistoryPage(items=items, total=total)


def suppress(
    db: Session,
    *,
    tenant_id: int,
    phone: str,
    reason: SuppressionReason = SuppressionReason.MANUAL,
    note: Optional[str] = None,
    created_by_user_id: Optional[int] = None,
) -> Suppression:
    """Add a number to the do-not-call list.

    Normalised first, so a number added as ``0406 511 984`` also blocks
    ``+61406511984``. A suppression that does not match the stored form is not
    a suppression.
    """
    parsed = normalise_phone(phone, default_region_for_tenant(db, tenant_id))
    if not parsed.is_valid or not parsed.e164:
        raise ValidationError(
            parsed.error or "That number could not be read. Use international format."
        )

    existing = db.execute(
        select(Suppression).where(
            Suppression.tenant_id == tenant_id, Suppression.phone_e164 == parsed.e164
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.reason = reason
        existing.note = note
        existing.expires_at = None
        db.flush()
        return existing

    record = Suppression(
        tenant_id=tenant_id,
        phone_e164=parsed.e164,
        reason=reason,
        note=note,
        created_by_user_id=created_by_user_id,
    )
    db.add(record)
    db.flush()
    return record


def unsuppress(db: Session, *, tenant_id: int, phone: str) -> bool:
    parsed = normalise_phone(phone, default_region_for_tenant(db, tenant_id))
    if not parsed.e164:
        return False
    record = db.execute(
        select(Suppression).where(
            Suppression.tenant_id == tenant_id, Suppression.phone_e164 == parsed.e164
        )
    ).scalar_one_or_none()
    if record is None:
        return False
    db.delete(record)
    db.flush()
    return True


# --------------------------------------------------------------------- erasure
def erase_contact(db: Session, *, tenant_id: int, customer: Customer) -> dict:
    """Delete a contact and detach its call history.

    The platform previously had no delete path for anything, which made an
    erasure request impossible to satisfy. Calls are retained with the contact
    link cleared and identifying artifacts removed: the billing record and the
    caller-ID reputation evidence must survive, the person's data must not.
    """
    from app.models.calling import Call

    calls = db.execute(
        select(Call).where(Call.tenant_id == tenant_id, Call.customer_id == customer.id)
    ).scalars().all()

    for call in calls:
        call.customer_id = None
        call.to_number = "[erased]"
        call.transcript = None
        call.summary = None
        call.recording_url = None
        call.provider_payload = None

    db.delete(customer)
    db.flush()
    return {"calls_anonymised": len(calls)}

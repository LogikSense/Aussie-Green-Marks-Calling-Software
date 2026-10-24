"""Contacts and the suppression list.

Every route is tenant-scoped through :class:`TenantScope`. The equivalent
endpoints previously returned every contact in the database — including SSN
fragments, dates of birth and security answers — to any authenticated user,
and two of the import endpoints required no authentication at all.
"""
from __future__ import annotations

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from sqlalchemy import func, or_, select

from app.core.deps import AdminScope, Scope
from app.core.errors import NotFoundError, ConflictError, ValidationError
from app.core.phone import normalise_phone
from app.core.ratelimit import Limit, limiter
from app.models.crm import Customer, CustomerNote, Suppression
from app.models.enums import WebhookEvent
from app.models.tenancy import User
from app.schemas.common import Acknowledged, Page, PageParams
from app.schemas.models import (
    ContactCreateRequest,
    ContactHistoryItemOut,
    ContactUpdateRequest,
    ContactDetailOut,
    ContactOut,
    ImportReportOut,
    NoteCreateRequest,
    NoteOut,
    SuppressionCreateRequest,
    SuppressionOut,
)
from app.services import contacts as contact_service, events

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/contacts", tags=["contacts"])

#: Spreadsheets are read entirely into memory to be parsed, so the ceiling is a
#: memory bound as much as an upload one.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

#: Imports are expensive and rarely legitimate in bulk; per tenant.
IMPORT_LIMIT = Limit(requests=20, window_seconds=3600)


def _to_out(customer: Customer) -> ContactOut:
    out = ContactOut.model_validate(customer)
    if customer.phone_e164 is None:
        parsed = normalise_phone(customer.phone_raw)
        out.unreachable_reason = parsed.error or "The phone number could not be read."
    return out


@router.get("", response_model=Page[ContactOut])
def list_contacts(
    scope: Scope,
    params: Annotated[PageParams, Depends()],
    search: Optional[str] = Query(None, max_length=128),
    status_filter: Optional[str] = Query(None, alias="status", max_length=64),
    unreachable_only: bool = False,
) -> Page[ContactOut]:
    query = scope.query(Customer)

    if search:
        term = f"%{search.strip().lower()}%"
        query = query.where(
            or_(
                func.lower(Customer.first_name).like(term),
                func.lower(Customer.last_name).like(term),
                func.lower(Customer.email).like(term),
                Customer.phone_e164.like(term),
                Customer.phone_raw.like(term),
                func.lower(Customer.external_id).like(term),
            )
        )
    if status_filter:
        query = query.where(Customer.status == status_filter)
    if unreachable_only:
        query = query.where(Customer.phone_e164.is_(None))

    total = scope.db.execute(
        select(func.count()).select_from(query.subquery())
    ).scalar_one()
    rows = (
        scope.db.execute(
            query.order_by(Customer.id.desc()).offset(params.offset).limit(params.limit)
        )
        .scalars()
        .all()
    )
    return Page.of([_to_out(row) for row in rows], total=total, params=params)


@router.get("/statuses", response_model=list[str])
def list_statuses(scope: Scope) -> list[str]:
    """The contact statuses this organisation actually uses, most common first.

    Status is free text — an organisation's own vocabulary — so the choices
    offered anywhere are the ones in its data, not a list kept in code.
    """
    rows = scope.db.execute(
        select(Customer.status, func.count(Customer.id))
        .where(Customer.tenant_id == scope.tenant_id)
        .group_by(Customer.status)
        .order_by(func.count(Customer.id).desc(), Customer.status)
    ).all()
    return [status for status, _count in rows if status]


@router.get("/{contact_id}", response_model=ContactDetailOut)
def get_contact(contact_id: int, scope: Scope) -> ContactDetailOut:
    customer = scope.get(Customer, contact_id, label="Contact")
    detail = ContactDetailOut.model_validate(customer)
    if customer.phone_e164 is None:
        detail.unreachable_reason = normalise_phone(customer.phone_raw).error
    return detail


@router.post("", response_model=ContactDetailOut, status_code=status.HTTP_201_CREATED)
def create_contact(data: ContactCreateRequest, scope: Scope) -> ContactDetailOut:
    region = data.country or contact_service.default_region_for_tenant(
        scope.db, scope.tenant_id
    )
    parsed = normalise_phone(data.phone, region)

    external_id = (data.external_id or "").strip() or f"manual-{parsed.e164 or data.phone}"
    existing = scope.db.execute(
        scope.query(Customer).where(Customer.external_id == external_id)
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("A contact with that reference already exists.")

    customer = Customer(
        external_id=external_id[:255],
        first_name=data.first_name,
        last_name=data.last_name,
        phone_raw=data.phone[:64],
        phone_e164=parsed.e164,
        phone_country=parsed.country,
        phone_type=parsed.number_type,
        email=data.email,
        timezone=data.timezone,
        source="manual",
        status="new",
    )
    scope.add(customer)
    scope.db.flush()
    events.emit(
        scope.db, tenant_id=scope.tenant_id, event=WebhookEvent.CONTACT_CREATED,
        data=events.as_json(ContactOut.model_validate(customer)),
    )
    scope.commit()

    detail = ContactDetailOut.model_validate(customer)
    if not parsed.is_valid:
        detail.unreachable_reason = parsed.error
    return detail


@router.patch("/{contact_id}", response_model=ContactDetailOut)
def update_contact(
    contact_id: int, data: ContactUpdateRequest, scope: Scope
) -> ContactDetailOut:
    """Change a contact's details.

    A changed number goes through the same parsing as a new contact and, like
    a new contact, is stored even when it cannot be dialled — with the reason
    returned — rather than refused: an operator correcting a typo one digit at
    a time must be able to save each step.
    """
    customer = scope.get(Customer, contact_id, label="Contact")
    payload = data.model_dump(exclude_unset=True)
    region = payload.pop("country", None)
    unreachable: Optional[str] = None

    if (phone := payload.pop("phone", None)) is not None:
        parsed = normalise_phone(
            phone,
            region or contact_service.default_region_for_tenant(scope.db, scope.tenant_id),
        )
        customer.phone_raw = phone[:64]
        customer.phone_e164 = parsed.e164
        customer.phone_country = parsed.country
        customer.phone_type = parsed.number_type
        if not parsed.is_valid:
            unreachable = parsed.error

    for field, value in payload.items():
        setattr(customer, field, value)

    scope.commit()
    detail = ContactDetailOut.model_validate(customer)
    detail.unreachable_reason = unreachable
    return detail


@router.get("/{contact_id}/history", response_model=Page[ContactHistoryItemOut])
def contact_history(
    contact_id: int, scope: Scope, params: Annotated[PageParams, Depends()]
) -> Page[ContactHistoryItemOut]:
    """Calls, hand-offs and notes for one contact, newest first, as one list."""
    customer = scope.get(Customer, contact_id, label="Contact")
    result = contact_service.history(
        scope.db, tenant_id=scope.tenant_id, customer=customer,
        limit=params.limit, offset=params.offset,
    )
    return Page.of(
        [ContactHistoryItemOut.model_validate(item) for item in result.items],
        total=result.total,
        params=params,
    )


@router.get("/{contact_id}/notes", response_model=Page[NoteOut])
def list_notes(
    contact_id: int, scope: Scope, params: Annotated[PageParams, Depends()]
) -> Page[NoteOut]:
    customer = scope.get(Customer, contact_id, label="Contact")
    query = scope.query(CustomerNote).where(CustomerNote.customer_id == customer.id)
    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = scope.db.execute(
        query.order_by(CustomerNote.created_at.desc(), CustomerNote.id.desc())
        .offset(params.offset).limit(params.limit)
    ).scalars().all()
    return Page.of([_note_out(scope, note) for note in rows], total=total, params=params)


@router.post("/{contact_id}/notes", response_model=NoteOut, status_code=status.HTTP_201_CREATED)
def add_note(contact_id: int, data: NoteCreateRequest, scope: Scope) -> NoteOut:
    customer = scope.get(Customer, contact_id, label="Contact")
    note = contact_service.add_note(
        scope.db, customer=customer, author_user_id=scope.user_id, body=data.body
    )
    scope.commit()
    return _note_out(scope, note)


@router.delete("/{contact_id}/notes/{note_id}", response_model=Acknowledged)
def delete_note(contact_id: int, note_id: int, scope: Scope) -> Acknowledged:
    customer = scope.get(Customer, contact_id, label="Contact")
    note = scope.get(CustomerNote, note_id, label="Note")
    if note.customer_id != customer.id:
        raise NotFoundError("Note not found.")
    contact_service.delete_note(scope.db, note=note, actor=scope.user)
    scope.commit()
    return Acknowledged(message="Note removed.")


def _note_out(scope: Scope, note: CustomerNote) -> NoteOut:
    out = NoteOut.model_validate(note)
    if note.author_user_id:
        author = scope.db.get(User, note.author_user_id)
        out.author_name = (author.full_name or author.email) if author else None
    return out


@router.post("/import", response_model=ImportReportOut)
async def import_contacts(
    scope: Scope,
    file: Annotated[UploadFile, File(description="CSV or Excel file")],
    country: Optional[str] = Query(None, min_length=2, max_length=2),
) -> ImportReportOut:
    """Upload a contact list.

    Authenticated and tenant-scoped, unlike the endpoints this replaces. Every
    row that could not be used is returned with the reason, rather than being
    counted and discarded.
    """
    limiter.check("contact_import", str(scope.tenant_id), IMPORT_LIMIT)

    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValidationError(
            f"That file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)}MB. "
            "Split it into smaller files."
        )
    if not content:
        raise ValidationError("That file is empty.")

    rows, mapping = contact_service.parse_spreadsheet(content, file.filename or "upload.csv")
    report = contact_service.import_rows(
        scope.db,
        tenant_id=scope.tenant_id,
        rows=rows,
        mapping=mapping,
        default_region=country,
    )
    events.emit(
        scope.db, tenant_id=scope.tenant_id, event=WebhookEvent.CONTACTS_IMPORTED,
        data={
            "filename": file.filename,
            "imported": report.imported,
            "updated": report.updated,
            "skipped": report.skipped,
            "unreachable": report.unreachable,
            "total": report.total,
        },
    )
    scope.commit()
    logger.info(
        "contacts_imported tenant_id=%s imported=%s updated=%s unreachable=%s",
        scope.tenant_id,
        report.imported,
        report.updated,
        report.unreachable,
    )
    return ImportReportOut.model_validate(report.as_dict())


@router.delete("/{contact_id}", response_model=Acknowledged)
def delete_contact(contact_id: int, scope: AdminScope) -> Acknowledged:
    """Erase a contact.

    Call records are kept with their contact link and identifying artifacts
    removed: billing and caller-ID reputation evidence must survive, the
    person's data must not.
    """
    customer = scope.get(Customer, contact_id, label="Contact")
    result = contact_service.erase_contact(
        scope.db, tenant_id=scope.tenant_id, customer=customer
    )
    scope.commit()
    return Acknowledged(
        message=(
            f"Contact erased. {result['calls_anonymised']} call record"
            f"{'s' if result['calls_anonymised'] != 1 else ''} anonymised."
        )
    )


# ------------------------------------------------------------- suppression
suppression_router = APIRouter(prefix="/suppressions", tags=["contacts"])


@suppression_router.get("", response_model=Page[SuppressionOut])
def list_suppressions(
    scope: Scope, params: Annotated[PageParams, Depends()]
) -> Page[SuppressionOut]:
    query = scope.query(Suppression)
    total = scope.db.execute(select(func.count()).select_from(query.subquery())).scalar_one()
    rows = (
        scope.db.execute(
            query.order_by(Suppression.id.desc()).offset(params.offset).limit(params.limit)
        )
        .scalars()
        .all()
    )
    return Page.of(
        [SuppressionOut.model_validate(row) for row in rows], total=total, params=params
    )


@suppression_router.post(
    "", response_model=SuppressionOut, status_code=status.HTTP_201_CREATED
)
def add_suppression(data: SuppressionCreateRequest, scope: Scope) -> SuppressionOut:
    """Add a number to the do-not-call list.

    Takes effect on the next dial attempt: the dialer checks this list before
    every call.
    """
    record = contact_service.suppress(
        scope.db,
        tenant_id=scope.tenant_id,
        phone=data.phone,
        reason=data.reason,
        note=data.note,
        created_by_user_id=scope.user_id,
    )
    scope.commit()
    return SuppressionOut.model_validate(record)


@suppression_router.delete("/{phone}", response_model=Acknowledged)
def remove_suppression(phone: str, scope: AdminScope) -> Acknowledged:
    removed = contact_service.unsuppress(
        scope.db, tenant_id=scope.tenant_id, phone=phone
    )
    scope.commit()
    if not removed:
        return Acknowledged(ok=False, message="That number is not on the list.")
    return Acknowledged(message="Removed from the do-not-call list.")

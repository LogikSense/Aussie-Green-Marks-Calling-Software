"""Reporting aggregates.

SCL-01 in the audit: the statistics endpoint ran ``db.query(CampaignLead).all()``
— every lead row, each carrying a JSON blob with the full transcript — and
aggregated in a Python loop, while two dashboard components polled it every
thirty seconds per open browser tab. At a hundred thousand calls that is a
multi-gigabyte read per poll.

Everything here aggregates in the database, returns bounded result sets, and is
scoped to one tenant. The time series is produced by a single grouped query
rather than one query per bucket.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal, Optional

from sqlalchemy import Select, and_, case, func, select
from sqlalchemy.orm import Session

from app.models.billing import Transaction
from app.models.calling import Call, Campaign, CampaignLead
from app.models.crm import Customer
from app.models.enums import (
    CallOutcome,
    CallStatus,
    CampaignStatus,
    LeadStatus,
    TransactionType,
)

Granularity = Literal["hour", "day", "week"]

CONNECTED = [
    CallOutcome.ANSWERED_HUMAN.value,
    CallOutcome.CONNECTED.value,
    CallOutcome.VOICEMAIL.value,
]


@dataclass(frozen=True)
class Period:
    start: datetime
    end: datetime

    @classmethod
    def last_days(cls, days: int) -> "Period":
        end = datetime.now(timezone.utc)
        return cls(start=end - timedelta(days=days), end=end)


def _tenant_calls(tenant_id: int, period: Period) -> Select:
    return select(Call).where(
        Call.tenant_id == tenant_id,
        Call.created_at >= period.start,
        Call.created_at <= period.end,
    )


# ------------------------------------------------------------------- overview
def call_summary(db: Session, *, tenant_id: int, period: Period) -> dict:
    """Headline call counts, in one grouped query.

    Outcomes are reported as their own counts rather than collapsed into a
    single "successful" figure, because "reached a person", "reached voicemail"
    and "the carrier failed" mean different things to whoever reads this.
    """
    rows = db.execute(
        select(Call.outcome, func.count(Call.id), func.coalesce(func.sum(Call.duration_seconds), 0))
        .where(
            Call.tenant_id == tenant_id,
            Call.created_at >= period.start,
            Call.created_at <= period.end,
        )
        .group_by(Call.outcome)
    ).all()

    by_outcome = {
        (outcome.value if outcome is not None else "in_progress"): {
            "calls": int(count or 0),
            "talk_seconds": int(seconds or 0),
        }
        for outcome, count, seconds in rows
    }

    total = sum(entry["calls"] for entry in by_outcome.values())
    connected = sum(
        by_outcome.get(value, {}).get("calls", 0) for value in CONNECTED
    )
    scored = sum(
        entry["calls"]
        for outcome, entry in by_outcome.items()
        if outcome in {o.value for o in CallOutcome if o.counts_toward_answer_rate}
    )

    return {
        "total_calls": total,
        "connected_calls": connected,
        # None, not zero: with no delivered attempts there is no rate to report.
        "answer_rate": (connected / scored) if scored else None,
        "scored_attempts": scored,
        "talk_seconds": sum(entry["talk_seconds"] for entry in by_outcome.values()),
        "by_outcome": by_outcome,
    }


def contact_summary(db: Session, *, tenant_id: int) -> dict:
    total, dialable = db.execute(
        select(
            func.count(Customer.id),
            func.sum(case((Customer.phone_e164.is_not(None), 1), else_=0)),
        ).where(Customer.tenant_id == tenant_id)
    ).one()
    return {
        "total": int(total or 0),
        "dialable": int(dialable or 0),
        # Surfaced deliberately: a contact whose number could not be parsed is
        # invisible work an operator needs to fix, not a silent skip.
        "unreachable": int(total or 0) - int(dialable or 0),
    }


def campaign_summary(db: Session, *, tenant_id: int) -> dict:
    rows = db.execute(
        select(Campaign.status, func.count(Campaign.id))
        .where(Campaign.tenant_id == tenant_id)
        .group_by(Campaign.status)
    ).all()
    counts = {status.value: int(count) for status, count in rows}
    return {
        "total": sum(counts.values()),
        "running": counts.get(CampaignStatus.RUNNING.value, 0),
        "paused": counts.get(CampaignStatus.PAUSED.value, 0),
        "completed": counts.get(CampaignStatus.COMPLETED.value, 0),
        "draft": counts.get(CampaignStatus.DRAFT.value, 0),
    }


def spend_summary(db: Session, *, tenant_id: int, period: Period) -> dict:
    spent = db.execute(
        select(func.coalesce(func.sum(Transaction.amount), 0)).where(
            Transaction.tenant_id == tenant_id,
            Transaction.type == TransactionType.USAGE,
            Transaction.created_at >= period.start,
        )
    ).scalar_one()
    return {"credits_used": abs(Decimal(str(spent or 0)))}


def overview(db: Session, *, tenant_id: int, days: int = 30) -> dict:
    period = Period.last_days(days)
    return {
        "period_days": days,
        "calls": call_summary(db, tenant_id=tenant_id, period=period),
        "contacts": contact_summary(db, tenant_id=tenant_id),
        "campaigns": campaign_summary(db, tenant_id=tenant_id),
        "spend": spend_summary(db, tenant_id=tenant_id, period=period),
    }


# ---------------------------------------------------------------- time series
def _bucket_expression(granularity: Granularity, dialect: str):
    """Truncate a timestamp to the requested bucket.

    ``date_trunc`` is PostgreSQL; SQLite (used by the test suite) has no
    equivalent, so ``strftime`` produces the same buckets there.
    """
    if dialect == "postgresql":
        return func.date_trunc(granularity, Call.created_at)
    patterns = {
        "hour": "%Y-%m-%d %H:00:00",
        "day": "%Y-%m-%d 00:00:00",
        "week": "%Y-%W",
    }
    return func.strftime(patterns[granularity], Call.created_at)


def call_volume_series(
    db: Session,
    *,
    tenant_id: int,
    days: int = 30,
    granularity: Granularity = "day",
) -> list[dict]:
    """Calls per bucket, split by whether they connected.

    This is what the dashboard's "Volume Performance" panel was always meant to
    plot; it previously rendered a permanent empty state because no endpoint
    produced a series at all.
    """
    period = Period.last_days(days)
    bucket = _bucket_expression(granularity, db.bind.dialect.name).label("bucket")

    rows = db.execute(
        select(
            bucket,
            func.count(Call.id).label("calls"),
            func.sum(case((Call.outcome.in_(CONNECTED), 1), else_=0)).label("connected"),
            func.coalesce(func.sum(Call.duration_seconds), 0).label("talk_seconds"),
        )
        .where(
            Call.tenant_id == tenant_id,
            Call.created_at >= period.start,
            Call.created_at <= period.end,
        )
        .group_by(bucket)
        .order_by(bucket)
    ).all()

    return [
        {
            "bucket": row.bucket.isoformat() if hasattr(row.bucket, "isoformat") else str(row.bucket),
            "calls": int(row.calls or 0),
            "connected": int(row.connected or 0),
            "talk_seconds": int(row.talk_seconds or 0),
        }
        for row in rows
    ]


def outcome_breakdown(db: Session, *, tenant_id: int, days: int = 30) -> list[dict]:
    """Every outcome with a count, ordered by frequency.

    Feeds a chart whose segments sum to the total — the previous funnel drew
    fixed bar widths (100%, 90%, 70%…) unrelated to the numbers beside them.
    """
    period = Period.last_days(days)
    rows = db.execute(
        select(Call.outcome, func.count(Call.id))
        .where(
            Call.tenant_id == tenant_id,
            Call.created_at >= period.start,
            Call.outcome.is_not(None),
        )
        .group_by(Call.outcome)
        .order_by(func.count(Call.id).desc())
    ).all()
    return [
        {"outcome": outcome.value, "calls": int(count)}
        for outcome, count in rows
        if outcome is not None
    ]


# ------------------------------------------------------------------ campaigns
def campaign_progress(db: Session, *, tenant_id: int, campaign_id: int) -> dict:
    """Real progress for one campaign.

    ``calls_made`` and ``success_rate`` used to be columns written once at
    creation and never again, so every campaign card read 0% forever. They are
    computed here instead of stored, which means they cannot drift.
    """
    lead_rows = db.execute(
        select(CampaignLead.status, func.count(CampaignLead.id))
        .where(
            CampaignLead.tenant_id == tenant_id, CampaignLead.campaign_id == campaign_id
        )
        .group_by(CampaignLead.status)
    ).all()
    leads = {status.value: int(count) for status, count in lead_rows}
    total_leads = sum(leads.values())

    calls, connected, talk = db.execute(
        select(
            func.count(Call.id),
            func.sum(case((Call.outcome.in_(CONNECTED), 1), else_=0)),
            func.coalesce(func.sum(Call.duration_seconds), 0),
        ).where(Call.tenant_id == tenant_id, Call.campaign_id == campaign_id)
    ).one()

    calls = int(calls or 0)
    connected = int(connected or 0)
    finished = sum(
        leads.get(status.value, 0)
        for status in (
            LeadStatus.COMPLETED,
            LeadStatus.EXHAUSTED,
            LeadStatus.SUPPRESSED,
            LeadStatus.CANCELLED,
            LeadStatus.FAILED,
        )
    )

    return {
        "total_leads": total_leads,
        "leads_by_status": leads,
        "leads_remaining": total_leads - finished,
        "calls_made": calls,
        "connected_calls": connected,
        "connect_rate": (connected / calls) if calls else None,
        "talk_seconds": int(talk or 0),
        "progress": (finished / total_leads) if total_leads else 0.0,
    }


def agent_activity(db: Session, *, tenant_id: int, days: int = 30, limit: int = 20) -> list[dict]:
    """Per-user call activity, for the supervisor and manager views."""
    period = Period.last_days(days)
    rows = db.execute(
        select(
            Call.initiated_by_user_id,
            func.count(Call.id),
            func.sum(case((Call.outcome.in_(CONNECTED), 1), else_=0)),
            func.coalesce(func.sum(Call.duration_seconds), 0),
        )
        .where(
            Call.tenant_id == tenant_id,
            Call.created_at >= period.start,
            Call.initiated_by_user_id.is_not(None),
        )
        .group_by(Call.initiated_by_user_id)
        .order_by(func.count(Call.id).desc())
        .limit(limit)
    ).all()

    return [
        {
            "user_id": user_id,
            "calls": int(calls or 0),
            "connected": int(connected or 0),
            "talk_seconds": int(talk or 0),
        }
        for user_id, calls, connected, talk in rows
    ]

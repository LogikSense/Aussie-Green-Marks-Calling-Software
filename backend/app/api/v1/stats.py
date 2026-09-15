"""Dashboard statistics.

Every figure is a database aggregate over the caller's tenant. The endpoint
this replaces loaded every lead row — each with a JSON blob containing a full
transcript — and summed them in Python, twice per dashboard, every thirty
seconds per open tab.
"""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Query

from app.core.deps import Scope, SupervisorScope
from app.providers.outcomes import classify
from app.schemas.models import OutcomeCountOut, SeriesPointOut, StatsOverviewOut
from app.services import stats as stats_service

router = APIRouter(prefix="/stats", tags=["stats"])

#: Bounded so one request cannot ask the database to scan years of history.
MAX_PERIOD_DAYS = 365


@router.get("/overview", response_model=StatsOverviewOut)
def overview(
    scope: Scope,
    days: Annotated[int, Query(ge=1, le=MAX_PERIOD_DAYS)] = 30,
) -> StatsOverviewOut:
    return StatsOverviewOut.model_validate(
        stats_service.overview(scope.db, tenant_id=scope.tenant_id, days=days)
    )


@router.get("/calls/series", response_model=list[SeriesPointOut])
def call_series(
    scope: Scope,
    days: Annotated[int, Query(ge=1, le=MAX_PERIOD_DAYS)] = 30,
    granularity: Literal["hour", "day", "week"] = "day",
) -> list[SeriesPointOut]:
    """Call volume over time.

    This is the series the dashboard's volume chart was always meant to plot;
    it rendered a permanent empty state because no endpoint produced one.
    """
    return [
        SeriesPointOut.model_validate(point)
        for point in stats_service.call_volume_series(
            scope.db, tenant_id=scope.tenant_id, days=days, granularity=granularity
        )
    ]


@router.get("/calls/outcomes", response_model=list[OutcomeCountOut])
def outcome_breakdown(
    scope: Scope,
    days: Annotated[int, Query(ge=1, le=MAX_PERIOD_DAYS)] = 30,
) -> list[OutcomeCountOut]:
    """Counts per outcome, each with a plain-language label.

    The segments sum to the total, so a chart drawn from this is proportional —
    unlike the previous funnel, whose bar widths were fixed percentages
    unrelated to the numbers printed beside them.
    """
    rows = stats_service.outcome_breakdown(
        scope.db, tenant_id=scope.tenant_id, days=days
    )
    return [
        OutcomeCountOut(
            outcome=row["outcome"],
            calls=row["calls"],
            label=_label_for(row["outcome"]),
        )
        for row in rows
    ]


@router.get("/agents", response_model=list[dict])
def agent_activity(
    scope: SupervisorScope,
    days: Annotated[int, Query(ge=1, le=MAX_PERIOD_DAYS)] = 30,
) -> list[dict]:
    """Per-agent call activity. Supervisor and above."""
    return stats_service.agent_activity(scope.db, tenant_id=scope.tenant_id, days=days)


_OUTCOME_LABELS = {
    "answered_human": "Spoke with a person",
    "connected": "Connected",
    "voicemail": "Reached voicemail",
    "no_answer": "No answer",
    "busy": "Line busy",
    "rejected": "Call rejected",
    "invalid_number": "Number not valid",
    "carrier_blocked": "Blocked by a carrier",
    "provider_error": "Provider error",
    "cancelled": "Cancelled",
    "unknown": "Outcome not reported",
}


def _label_for(outcome: str) -> str:
    return _OUTCOME_LABELS.get(outcome, outcome.replace("_", " ").capitalize())

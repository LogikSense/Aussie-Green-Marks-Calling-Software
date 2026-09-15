"""Call reconciliation.

Webhooks are the fast path, not the only path. A call whose callback never
arrives must still resolve, because an unresolved call holds its lead in
``dialing`` for ever, never settles the credit held against it, and never
contributes to its caller ID's reputation.

Callbacks go missing for ordinary reasons:

* the deployment has no public HTTPS address yet (local development, or a
  server behind a firewall),
* the provider dropped or mis-delivered the event — every provider does,
  occasionally, and none of them guarantee delivery,
* the API was restarting when it was sent.

So the platform asks. Any call that has gone quiet for longer than expected is
fetched from its provider and folded in through exactly the same path a webhook
would have taken, which means billing, reputation and lead advancement happen
once and identically either way.

This is why ``PUBLIC_BASE_URL`` is an optimisation rather than a requirement:
without it results arrive a minute late instead of immediately, rather than not
at all.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.errors import ProviderError
from app.models.calling import Call
from app.models.enums import CallOutcome, CallStatus
from app.providers.registry import get_voice_provider
from app.services import calls as call_service

logger = logging.getLogger(__name__)

#: How long a call may go without an update before we ask the provider about
#: it. Long enough that a webhook arriving normally wins the race; short enough
#: that a missing one is not felt as a stall.
QUIET_AFTER_SECONDS = 45

#: A call still unresolved this long after it started is abandoned rather than
#: polled indefinitely. Comfortably longer than any sane call, so a genuine
#: long conversation is never cut short by the reconciler.
ABANDON_AFTER_MINUTES = 60

#: A call the provider never acknowledged. Nothing can resolve it, because no
#: call exists at the far end to ask about.
NEVER_PLACED_AFTER_MINUTES = 5

#: Calls examined per pass. Bounded so a backlog is worked through steadily
#: instead of in one burst against the provider's rate limit.
BATCH_SIZE = 25


@dataclass
class ReconcileResult:
    examined: int = 0
    resolved: int = 0
    abandoned: int = 0
    unavailable: int = 0


def find_quiet_calls(db: Session, *, limit: int = BATCH_SIZE) -> list[Call]:
    """Calls that should have reported by now and have not."""
    now = datetime.now(timezone.utc)
    quiet_cutoff = now - timedelta(seconds=QUIET_AFTER_SECONDS)

    return list(
        db.execute(
            select(Call)
            .where(
                Call.status.in_(
                    [CallStatus.QUEUED, CallStatus.RINGING, CallStatus.IN_PROGRESS]
                ),
                Call.updated_at <= quiet_cutoff,
            )
            .order_by(Call.updated_at)
            .limit(limit)
        )
        .scalars()
        .all()
    )


def _abandon(db: Session, call: Call, *, outcome: CallOutcome, reason: str) -> None:
    """Close a call the platform can no longer learn anything about.

    Recorded as the provider's failure rather than the recipient's: an outcome
    we never observed must not count against the caller ID's answer rate, and
    the held credit is returned rather than charged.
    """
    call.status = CallStatus.FAILED
    call.outcome = outcome
    call.provider_ended_reason = reason[:128]
    call.ended_at = call.ended_at or datetime.now(timezone.utc)
    call_service.finalise(db, call=call)
    logger.warning(
        "call_abandoned call_id=%s provider=%s reason=%s",
        call.id,
        call.provider.value,
        reason,
    )


async def reconcile_call(db: Session, call: Call) -> str:
    """Bring one call up to date. Returns what happened, for the caller's tally."""
    now = datetime.now(timezone.utc)
    started = call.started_at or call.queued_at or call.created_at

    # Never acknowledged by the provider: there is nothing to ask about.
    if not call.provider_call_id:
        if started and now - started > timedelta(minutes=NEVER_PLACED_AFTER_MINUTES):
            _abandon(
                db,
                call,
                outcome=CallOutcome.PROVIDER_ERROR,
                reason="provider-never-acknowledged",
            )
            return "abandoned"
        return "waiting"

    # Running far longer than any real call: stop polling it.
    if started and now - started > timedelta(minutes=ABANDON_AFTER_MINUTES):
        _abandon(
            db,
            call,
            outcome=CallOutcome.UNKNOWN,
            reason="no-provider-response-within-window",
        )
        return "abandoned"

    try:
        provider = get_voice_provider(db, call.tenant_id, call.provider)
        snapshot = await provider.fetch_call(call.provider_call_id)
    except ProviderError as exc:
        # A provider being unreachable is not the call's fault; leave it alone
        # and try again next pass.
        logger.info(
            "reconcile_unavailable call_id=%s provider=%s reason=%s",
            call.id,
            call.provider.value,
            exc.message,
        )
        return "unavailable"

    call_service.apply_snapshot(db, call=call, snapshot=snapshot)

    if call.status.is_terminal:
        logger.info(
            "call_reconciled call_id=%s outcome=%s source=poll",
            call.id,
            call.outcome.value if call.outcome else None,
        )
        return "resolved"

    # Still genuinely in progress. Touching the row resets the quiet timer so
    # the next poll is a further interval away, not immediate.
    call.updated_at = datetime.now(timezone.utc)
    return "in-progress"


async def run_once(db: Session, *, limit: int = BATCH_SIZE) -> ReconcileResult:
    """One reconciliation pass. Safe to run alongside webhook delivery: both
    go through ``apply_snapshot``, which is idempotent and never regresses a
    call that has already finished."""
    result = ReconcileResult()

    for call in find_quiet_calls(db, limit=limit):
        result.examined += 1
        try:
            outcome = await reconcile_call(db, call)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("reconcile_failed call_id=%s", call.id)
            continue

        if outcome == "resolved":
            result.resolved += 1
        elif outcome == "abandoned":
            result.abandoned += 1
        elif outcome == "unavailable":
            result.unavailable += 1

    if result.examined:
        logger.info(
            "reconcile_pass examined=%s resolved=%s abandoned=%s unavailable=%s",
            result.examined,
            result.resolved,
            result.abandoned,
            result.unavailable,
        )
    return result

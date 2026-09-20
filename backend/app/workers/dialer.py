"""The dialer worker loop.

Runs inside the API process by default so a small deployment needs one service,
and can be disabled with ``DIALER_ENABLED=false`` to run API-only instances
alongside dedicated workers. Because leads are claimed with ``SKIP LOCKED``,
every instance may run a worker safely.

Behaviour that matters in production:

* **Backs off when idle.** An empty queue does not mean polling the database
  every two seconds forever; the interval grows to a ceiling and resets the
  moment work appears.
* **Shuts down cleanly.** On stop it finishes the pass it is in and releases
  its claims, so a deploy does not strand leads for a lease period.
* **Never dies quietly.** An unexpected error is logged and the loop continues;
  a worker that exits on the first bad row would stop an entire campaign.
"""
from __future__ import annotations

import asyncio
import time
import logging
import os
import secrets
import signal
from datetime import datetime, timezone

from sqlalchemy import update

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.calling import CampaignLead
from app.models.enums import LeadStatus
from app.services import dialer, numbers as number_service, reconciliation, webhooks as webhook_service

logger = logging.getLogger(__name__)

MAX_IDLE_INTERVAL_SECONDS = 30.0

#: The worker running in this process, if any. Lets a route that creates work
#: wake it immediately instead of leaving a freshly started campaign waiting out
#: the idle backoff. Purely an optimisation: on other instances the poll
#: interval still picks the work up, so correctness never depends on it.
_local_worker: "DialerWorker | None" = None


def request_pass() -> bool:
    """Ask this process's worker to run a pass now. True if one was woken."""
    if _local_worker is None:
        return False
    return _local_worker.wake()


def worker_identity() -> str:
    """Stable per-process identity, so claims can be attributed and released."""
    return f"{os.uname().nodename[:24]}-{os.getpid()}-{secrets.token_hex(3)}"


class DialerWorker:
    def __init__(self, *, worker_id: str | None = None):
        self.worker_id = worker_id or worker_identity()
        self._stopping = asyncio.Event()
        self._wakeup = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Monotonic clock, so a wall-clock jump cannot skip or double a pass.
        # Zero means "never", so the first pass runs on the first tick.
        self._last_rotation_at: float = 0.0

    # ----------------------------------------------------------- lifecycle
    def start(self) -> None:
        if not settings.dialer_enabled:
            logger.info("dialer_disabled worker_id=%s", self.worker_id)
            return
        if self._task is not None:
            return
        global _local_worker
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.create_task(self.run(), name="dialer-worker")
        _local_worker = self
        logger.info("dialer_started worker_id=%s", self.worker_id)

    def wake(self) -> bool:
        """Cut the current idle wait short.

        Thread-safe: routes run on the event loop, but a background thread
        could also call this, so the event is set through the loop.
        """
        if self._task is None or self._loop is None:
            return False
        self._loop.call_soon_threadsafe(self._wakeup.set)
        return True

    async def stop(self, timeout: float = 15.0) -> None:
        if self._task is None:
            return
        self._stopping.set()
        try:
            await asyncio.wait_for(self._task, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("dialer_stop_timeout worker_id=%s", self.worker_id)
            self._task.cancel()
        finally:
            global _local_worker
            self._release_claims()
            self._task = None
            if _local_worker is self:
                _local_worker = None
            logger.info("dialer_stopped worker_id=%s", self.worker_id)

    def _release_claims(self) -> None:
        """Hand back anything this worker still holds, so a redeploy does not
        make leads wait out the claim lease."""
        try:
            with SessionLocal() as db:
                result = db.execute(
                    update(CampaignLead)
                    .where(
                        CampaignLead.claimed_by == self.worker_id,
                        CampaignLead.status == LeadStatus.DIALING,
                    )
                    .values(status=LeadStatus.PENDING, claimed_at=None, claimed_by=None)
                )
                db.commit()
                if result.rowcount:
                    logger.info(
                        "dialer_claims_released worker_id=%s count=%s",
                        self.worker_id,
                        result.rowcount,
                    )
        except Exception:  # pragma: no cover - shutdown path
            logger.exception("dialer_release_failed worker_id=%s", self.worker_id)

    # ---------------------------------------------------------------- loop
    async def run(self) -> None:
        interval = settings.dialer_poll_interval_seconds
        while not self._stopping.is_set():
            worked = False
            try:
                worked = await self._pass()
            except Exception:
                # A failure here must not take the worker down: the next pass
                # may well succeed, and a dead worker stops every campaign.
                logger.exception("dialer_pass_failed worker_id=%s", self.worker_id)

            interval = (
                settings.dialer_poll_interval_seconds
                if worked
                else min(interval * 1.5, MAX_IDLE_INTERVAL_SECONDS)
            )
            # Wake on a stop request, on new work being created in this
            # process, or when the interval elapses — whichever comes first.
            stop_wait = asyncio.ensure_future(self._stopping.wait())
            wake_wait = asyncio.ensure_future(self._wakeup.wait())
            done, pending = await asyncio.wait(
                {stop_wait, wake_wait},
                timeout=interval,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if wake_wait in done:
                self._wakeup.clear()
                interval = settings.dialer_poll_interval_seconds

    async def _pass(self) -> bool:
        with SessionLocal() as db:
            result = await dialer.run_once(
                db, worker_id=self.worker_id, batch_size=settings.dialer_batch_size
            )
        if result.claimed:
            logger.info(
                "dialer_pass worker_id=%s claimed=%s dialled=%s skipped=%s failed=%s",
                self.worker_id,
                result.claimed,
                result.dialled,
                result.skipped,
                result.failed,
            )

        # Calls whose callback never arrived are chased here. Runs on the same
        # loop as dialling because both are provider traffic and should share
        # one process's pacing — and because a deployment that cannot receive
        # webhooks still needs its calls to resolve.
        reconciled = await self._reconcile()
        await self._rotate_if_due()
        delivered = await self._deliver_webhooks()

        return result.dialled > 0 or reconciled or delivered

    async def _deliver_webhooks(self) -> bool:
        """Send due events. Cheap when there are none: one indexed query."""
        try:
            with SessionLocal() as db:
                outcome = await webhook_service.run_delivery_pass(db)
            if outcome.attempted:
                logger.info(
                    "webhook_pass worker_id=%s attempted=%s delivered=%s retried=%s failed=%s",
                    self.worker_id, outcome.attempted, outcome.delivered, outcome.retried, outcome.failed,
                )
            return outcome.attempted > 0
        except Exception:
            logger.exception("webhook_pass_failed worker_id=%s", self.worker_id)
            return False

    async def _rotate_if_due(self) -> None:
        """Score caller IDs and retire the ones that have earned it.

        On its own cadence rather than every tick: reputation moves over
        hours, and each rotation spends money. Never allowed to stop dialling.
        """
        now = time.monotonic()
        if now - self._last_rotation_at < settings.rotation_interval_seconds:
            return
        self._last_rotation_at = now
        try:
            with SessionLocal() as db:
                outcome = await number_service.run_rotation_pass(db)
            if outcome.rotated or outcome.capped or outcome.failed:
                logger.info(
                    "rotation_pass worker_id=%s examined=%s rotated=%s capped=%s failed=%s",
                    self.worker_id, outcome.examined, outcome.rotated, outcome.capped, outcome.failed,
                )
        except Exception:
            logger.exception("rotation_pass_failed worker_id=%s", self.worker_id)

    async def _reconcile(self) -> bool:
        try:
            with SessionLocal() as db:
                outcome = await reconciliation.run_once(db)
            return outcome.examined > 0
        except Exception:
            # Reconciliation failing must not stop dialling.
            logger.exception("reconcile_pass_failed worker_id=%s", self.worker_id)
            return False


async def run_standalone() -> None:  # pragma: no cover - process entrypoint
    """Entry point for a dedicated worker process.

    Run with: ``python -m app.workers.dialer``
    """
    from app.core.logging import configure_logging

    configure_logging()
    worker = DialerWorker()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(worker.stop()))
    worker.start()
    if worker._task is not None:
        await worker._task


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(run_standalone())

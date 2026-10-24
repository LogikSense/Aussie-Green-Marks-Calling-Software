"""v1 API surface."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.config import settings
from app.db.session import engine

from app.api.v1 import (
    api_keys,
    auth,
    automations,
    processes,
    billing,
    calls,
    campaigns,
    contacts,
    inbox,
    numbers,
    settings as settings_routes,
    stats,
    supervision,
    telephony,
    voices,
    webhooks,
)

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(auth.router)
api_router.include_router(contacts.router)
api_router.include_router(contacts.suppression_router)
api_router.include_router(campaigns.router)
api_router.include_router(calls.router)
api_router.include_router(numbers.router)
api_router.include_router(numbers.registration_router)
api_router.include_router(billing.router)
api_router.include_router(settings_routes.router)
api_router.include_router(api_keys.router)
api_router.include_router(stats.router)
api_router.include_router(supervision.router)
api_router.include_router(inbox.router)
api_router.include_router(telephony.router)
api_router.include_router(voices.router)
api_router.include_router(automations.router)
api_router.include_router(processes.router)
api_router.include_router(webhooks.router)


@api_router.get("/health", tags=["health"])
def health() -> dict:
    """Liveness only — no dependencies, so a database blip does not take the
    process out of the load balancer while it is still serving cached work."""
    return {
        "status": "ok",
        "service": settings.service_name,
        "environment": settings.environment,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@api_router.get("/health/ready", tags=["health"])
def readiness() -> dict:
    """Readiness — checks the dependencies a request actually needs.

    Used by deploys to decide whether to send traffic; reports which component
    is failing rather than a bare 503.
    """
    checks: dict[str, str] = {}

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "unavailable"

    from app.core.ratelimit import limiter

    checks["rate_limiting"] = "shared" if limiter.is_shared else "per-process"
    checks["webhooks"] = (
        "reachable" if settings.public_base_url.startswith("https://") else "no-public-url"
    )
    checks["dialer"] = "enabled" if settings.dialer_enabled else "disabled"

    ready = checks["database"] == "ok"
    # A probe that answers 200 while unready is a probe nothing can act on:
    # an orchestrator or load balancer routes on the status code, not the
    # body. 503 is what "do not send me traffic" looks like to them.
    return JSONResponse(
        {"ready": ready, "checks": checks},
        status_code=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
    )

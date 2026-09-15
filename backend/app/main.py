"""Application entry point.

``uvicorn app.main:app``

The dialer worker runs inside this process by default, so a small deployment is
one service. Set ``DIALER_ENABLED=false`` to run API-only instances alongside
dedicated workers (``python -m app.workers.dialer``); lead claiming uses
``SKIP LOCKED``, so any mix of the two is safe.
"""
from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.core.ratelimit import limiter
from app.workers.dialer import DialerWorker

logger = logging.getLogger(__name__)

worker = DialerWorker()


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    logger.info(
        "starting service=%s environment=%s dialer=%s rate_limiting=%s",
        settings.service_name,
        settings.environment,
        "on" if settings.dialer_enabled else "off",
        "shared" if limiter.is_shared else "per-process",
    )

    # Schema is applied by `alembic upgrade head` as a deploy step, never by the
    # application at boot: two instances starting together must not race to
    # alter the same tables.
    if settings.is_production and not limiter.is_shared:
        logger.warning(
            "rate_limiting_degraded: REDIS_URL is not set, so limits apply per "
            "process and do not hold across instances."
        )
    if not settings.public_base_url.startswith("https://"):
        logger.warning(
            "public_base_url_missing: provider callbacks cannot reach this "
            "deployment, so call outcomes and transcripts will not arrive on "
            "their own. Set PUBLIC_BASE_URL."
        )

    worker.start()
    try:
        yield
    finally:
        await worker.stop()
        logger.info("stopped service=%s", settings.service_name)


def create_app() -> FastAPI:
    application = FastAPI(
        title="Outcalling Platform API",
        version="2.0.0",
        description=(
            "AI voice calling platform. Authenticate with a bearer access token "
            "or an organisation API key."
        ),
        lifespan=lifespan,
        # Interactive docs expose every schema; useful in development, noise and
        # surface area in production.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None if settings.is_production else "/redoc",
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    # An explicit origin list, never "*". The previous configuration combined
    # allow_origins=["*"] with allow_credentials=True, which browsers reject
    # outright — so the credentialed path silently did not work.
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID", "Retry-After"],
        max_age=600,
    )

    @application.middleware("http")
    async def request_context(request: Request, call_next):
        """Attach a request id and log one line per request.

        Path only — never the query string, which is where a token ends up when
        a client puts one in a URL. Contact names and phone numbers are not
        logged here at all; the previous middleware logged full request bodies.
        """
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        request.state.request_id = request_id
        started = time.perf_counter()

        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "request_failed id=%s method=%s path=%s",
                request_id,
                request.method,
                request.url.path,
            )
            raise

        duration_ms = int((time.perf_counter() - started) * 1000)
        response.headers["X-Request-ID"] = request_id

        # Health checks would otherwise dominate the log at one line per second.
        if not request.url.path.startswith("/api/v1/health"):
            logger.info(
                "request id=%s method=%s path=%s status=%s duration_ms=%s",
                request_id,
                request.method,
                request.url.path,
                response.status_code,
                duration_ms,
            )
        return response

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if settings.is_production:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    register_exception_handlers(application)
    application.include_router(api_router)

    @application.get("/", include_in_schema=False)
    def root() -> dict:
        return {"service": settings.service_name, "docs": "/docs", "api": "/api/v1"}

    return application


app = create_app()

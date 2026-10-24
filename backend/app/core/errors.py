"""Application error types and their HTTP rendering.

Handlers live here so that every route reports failures the same way, and so
that an unexpected exception can never leak a stack trace, a SQL fragment or a
provider response body to a client.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any, Optional

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

#: Starlette renamed this constant; read it by value so the module works on
#: either version without emitting a deprecation warning.
_HTTP_422 = 422


class AppError(Exception):
    """Base class for errors that are safe to show a caller."""

    status_code: int = status.HTTP_400_BAD_REQUEST
    code: str = "bad_request"

    def __init__(self, message: str, *, details: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFoundError(AppError):
    status_code = status.HTTP_404_NOT_FOUND
    code = "not_found"


class PermissionDeniedError(AppError):
    status_code = status.HTTP_403_FORBIDDEN
    code = "permission_denied"


class AuthenticationError(AppError):
    status_code = status.HTTP_401_UNAUTHORIZED
    code = "unauthenticated"


class ConflictError(AppError):
    status_code = status.HTTP_409_CONFLICT
    code = "conflict"


class ValidationError(AppError):
    status_code = _HTTP_422
    code = "validation_failed"


class PaymentRequiredError(AppError):
    status_code = status.HTTP_402_PAYMENT_REQUIRED
    code = "insufficient_credit"


class RateLimitedError(AppError):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    code = "rate_limited"

    def __init__(self, message: str, *, retry_after: int = 60):
        super().__init__(message, details={"retry_after_seconds": retry_after})
        self.retry_after = retry_after


class ProviderError(AppError):
    """A third-party provider failed.

    The provider's raw response never reaches the client; it is logged with the
    same reference the client is given so support can join the two.
    """

    status_code = status.HTTP_502_BAD_GATEWAY
    code = "provider_error"

    def __init__(self, message: str, *, provider: str, upstream: Optional[str] = None):
        super().__init__(message, details={"provider": provider})
        self.provider = provider
        self.upstream = upstream


class ProviderNotConfiguredError(ProviderError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "provider_not_configured"


def _payload(code: str, message: str, details: dict[str, Any], reference: Optional[str] = None):
    body: dict[str, Any] = {"error": {"code": code, "message": message}}
    if details:
        body["error"]["details"] = details
    if reference:
        body["error"]["reference"] = reference
    return body


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        reference = None
        if isinstance(exc, ProviderError) and exc.upstream:
            reference = uuid.uuid4().hex[:12]
            logger.error(
                "provider_error ref=%s provider=%s path=%s upstream=%s",
                reference,
                exc.provider,
                request.url.path,
                exc.upstream[:1000],
            )
        headers = {}
        if isinstance(exc, RateLimitedError):
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(
            status_code=exc.status_code,
            content=_payload(exc.code, exc.message, exc.details, reference),
            headers=headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) else "Request failed."
        return JSONResponse(
            status_code=exc.status_code,
            content=_payload(_code_for_status(exc.status_code), detail, {}),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [
            {
                "field": ".".join(str(part) for part in error.get("loc", ()) if part != "body"),
                "message": error.get("msg", "Invalid value."),
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=_HTTP_422,
            content=_payload(
                "validation_failed", "Some fields need attention.", {"fields": fields}
            ),
        )

    @app.exception_handler(SQLAlchemyError)
    async def _db_error(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        reference = uuid.uuid4().hex[:12]
        logger.exception("database_error ref=%s path=%s", reference, request.url.path)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=_payload(
                "internal_error",
                "The request could not be completed. Quote the reference if you contact support.",
                {},
                reference,
            ),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        reference = uuid.uuid4().hex[:12]
        logger.exception("unhandled_error ref=%s path=%s", reference, request.url.path)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=_payload(
                "internal_error",
                "Something went wrong on our side. Quote the reference if you contact support.",
                {},
                reference,
            ),
        )


def _code_for_status(status_code: int) -> str:
    return {
        400: "bad_request",
        401: "unauthenticated",
        403: "permission_denied",
        404: "not_found",
        405: "method_not_allowed",
        409: "conflict",
        413: "payload_too_large",
        415: "unsupported_media_type",
        422: "validation_failed",
        429: "rate_limited",
        503: "service_unavailable",
    }.get(status_code, "error")

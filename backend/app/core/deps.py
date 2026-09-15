"""Request-scoped identity, tenancy and authorisation.

Tenancy is enforced *structurally*, not by remembering to add a filter. A route
receives a :class:`TenantScope`, and every read it performs goes through
``scope.query()`` / ``scope.get()``, which apply the tenant predicate for it.
A route that forgets to use the scope has no session to query with, so the
omission is a missing argument at import time rather than a data leak at
runtime.

Authorisation is separate from authentication: ``CurrentUser`` says who is
calling, ``require_role`` says whether they may.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Any, Callable, Iterable, Optional, TypeVar

from fastapi import Depends, Request
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.core.errors import AuthenticationError, NotFoundError, PermissionDeniedError
from app.core.security import TokenError, decode_access_token, hash_opaque_token
from app.db.session import get_db
from app.models.auth import ApiKey
from app.models.enums import Role, TenantStatus
from app.models.tenancy import Tenant, User

ModelT = TypeVar("ModelT")

#: Header carrying either a user access token or a programmatic API key.
_BEARER_PREFIX = "bearer "


def _bearer_token(request: Request) -> str:
    header = request.headers.get("Authorization") or ""
    if not header.lower().startswith(_BEARER_PREFIX):
        raise AuthenticationError("Sign in to continue.")
    token = header[len(_BEARER_PREFIX):].strip()
    if not token:
        raise AuthenticationError("Sign in to continue.")
    return token


def _load_active_user(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise AuthenticationError("This account is no longer active.")
    tenant = db.get(Tenant, user.tenant_id)
    if tenant is None or tenant.status != TenantStatus.ACTIVE:
        raise AuthenticationError("This organisation's access has been suspended.")
    return user


def get_current_user(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> User:
    """Resolve the caller from a user access token or a database API key.

    There is no fallback that maps an unknown credential onto a privileged
    account: an unrecognised token is rejected.
    """
    token = _bearer_token(request)

    try:
        payload = decode_access_token(token)
    except TokenError:
        payload = None

    if payload is not None:
        try:
            user_id = int(payload.get("sub", ""))
        except (TypeError, ValueError):
            raise AuthenticationError("This session is no longer valid.")
        user = _load_active_user(db, user_id)
        # A token minted before a tenant move or a role change must not keep
        # acting on the old claims.
        if payload.get("tid") != user.tenant_id or payload.get("role") != user.role.value:
            raise AuthenticationError("Your access has changed. Sign in again.")
        request.state.auth_method = "access_token"
        return user

    api_key = _resolve_api_key(db, token)
    if api_key is None:
        raise AuthenticationError("The credentials supplied are not valid.")
    user = _load_active_user(db, api_key.user_id)
    if api_key.tenant_id != user.tenant_id:
        raise AuthenticationError("This API key is no longer valid for its organisation.")
    request.state.auth_method = "api_key"
    request.state.api_key_id = api_key.id
    return user


def _resolve_api_key(db: Session, token: str) -> Optional[ApiKey]:
    record = db.execute(
        select(ApiKey).where(
            ApiKey.key_hash == hash_opaque_token(token),
            ApiKey.is_active.is_(True),
            ApiKey.revoked_at.is_(None),
        )
    ).scalar_one_or_none()
    if record is None:
        return None

    now = datetime.now(timezone.utc)
    if record.expires_at is not None and record.expires_at <= now:
        raise AuthenticationError("This API key has expired.")

    # Last-used is best-effort telemetry; it must never fail the request or
    # leave the caller's transaction dirty.
    try:
        record.last_used_at = now
        db.commit()
    except Exception:  # pragma: no cover - telemetry only
        db.rollback()
    return record


CurrentUser = Annotated[User, Depends(get_current_user)]


class TenantScope:
    """The caller's identity plus a session that can only see their tenant."""

    __slots__ = ("db", "user", "request")

    def __init__(self, db: Session, user: User, request: Request):
        self.db = db
        self.user = user
        self.request = request

    # ------------------------------------------------------------- identity
    @property
    def tenant_id(self) -> int:
        return self.user.tenant_id

    @property
    def user_id(self) -> int:
        return self.user.id

    @property
    def role(self) -> Role:
        return self.user.role

    def has_role(self, required: Role) -> bool:
        return self.user.role.satisfies(required)

    def require(self, required: Role) -> None:
        if not self.has_role(required):
            raise PermissionDeniedError(
                f"This action needs the {required.value} role."
            )

    # --------------------------------------------------------------- access
    def query(self, model: type[ModelT], *extra_models: Any) -> Select:
        """A SELECT already constrained to this tenant.

        ``model`` must carry ``tenant_id``; a model that does not is a
        programming error rather than a reason to return unscoped rows.
        """
        tenant_column = getattr(model, "tenant_id", None)
        if tenant_column is None:
            raise TypeError(
                f"{model.__name__} has no tenant_id and cannot be queried through a tenant scope."
            )
        statement = select(model, *extra_models) if extra_models else select(model)
        return statement.where(tenant_column == self.tenant_id)

    def get(self, model: type[ModelT], entity_id: Any, *, label: Optional[str] = None) -> ModelT:
        """Fetch one row of this tenant, or raise a 404.

        A row belonging to another tenant reports "not found", never
        "forbidden": a distinguishable response would confirm the record exists.
        """
        instance = self.db.execute(
            self.query(model).where(model.id == entity_id)  # type: ignore[attr-defined]
        ).scalar_one_or_none()
        if instance is None:
            raise NotFoundError(f"{label or model.__name__} not found.")
        return instance

    def find(self, model: type[ModelT], entity_id: Any) -> Optional[ModelT]:
        return self.db.execute(
            self.query(model).where(model.id == entity_id)  # type: ignore[attr-defined]
        ).scalar_one_or_none()

    def owns(self, instance: Any) -> bool:
        return getattr(instance, "tenant_id", None) == self.tenant_id

    # ----------------------------------------------------------- mutations
    def add(self, instance: ModelT) -> ModelT:
        """Persist a row, stamping the tenant so a caller cannot set another."""
        if hasattr(instance, "tenant_id"):
            setattr(instance, "tenant_id", self.tenant_id)
        self.db.add(instance)
        return instance

    def commit(self) -> None:
        self.db.commit()

    def flush(self) -> None:
        self.db.flush()

    @property
    def client_ip(self) -> Optional[str]:
        client = self.request.client
        return client.host if client else None


def get_tenant_scope(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    user: CurrentUser,
) -> TenantScope:
    return TenantScope(db=db, user=user, request=request)


Scope = Annotated[TenantScope, Depends(get_tenant_scope)]


def require_role(required: Role) -> Callable[..., TenantScope]:
    """Dependency factory gating a route on a minimum role.

    Roles are ordered (agent < supervisor < admin), so a gate names the lowest
    role that may act rather than enumerating every role that may.
    """

    def _dependency(scope: Scope) -> TenantScope:
        scope.require(required)
        return scope

    return _dependency


SupervisorScope = Annotated[TenantScope, Depends(require_role(Role.SUPERVISOR))]
AdminScope = Annotated[TenantScope, Depends(require_role(Role.ADMIN))]


def require_self_or_role(scope: TenantScope, target_user_id: int, required: Role) -> None:
    """Allow a user to act on their own resources, or a senior role on anyone's."""
    if scope.user_id == target_user_id:
        return
    scope.require(required)

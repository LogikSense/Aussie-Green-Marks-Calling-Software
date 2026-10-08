"""Authentication endpoints."""
from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.orm import Session

from app.core.deps import SupervisorScope, AdminScope, CurrentUser, Scope
from app.core.errors import AuthenticationError
from app.core.ratelimit import (
    LOGIN_PER_ACCOUNT,
    LOGIN_PER_IP,
    PASSWORD_RESET_PER_ACCOUNT,
    REGISTER_PER_IP,
    TOKEN_REFRESH_PER_IP,
    client_ip,
    limiter,
)
from app.db.session import get_db
from app.schemas.common import Acknowledged
from app.schemas.models import (
    ChangePasswordRequest,
    ForgotPasswordRequest,
    InviteUserRequest,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    SessionOut,
    MeOut,
    ProfileUpdate,
    UserOut,
)
from app.services import auth as auth_service, email as email_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

DbSession = Annotated[Session, Depends(get_db)]

#: Returned whether or not the address has an account, so the endpoint cannot
#: be used to discover which email addresses are registered.
RESET_ACKNOWLEDGEMENT = (
    "If that email address has an account, a reset link is on its way."
)


def _session_response(session: auth_service.Session_) -> SessionOut:
    return SessionOut(
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        expires_in=session.expires_in,
        user=UserOut.model_validate(session.user),
    )


@router.post("/register", response_model=SessionOut, status_code=status.HTTP_201_CREATED)
def register(data: RegisterRequest, request: Request, db: DbSession) -> SessionOut:
    """Create an organisation and sign in as its administrator."""
    limiter.check("register", client_ip(request), REGISTER_PER_IP)

    user = auth_service.register_organisation(
        db,
        email=data.email,
        password=data.password,
        full_name=data.full_name,
        organisation_name=data.organisation_name,
    )
    session = auth_service.issue_session(
        db,
        user,
        user_agent=request.headers.get("user-agent"),
        ip_address=client_ip(request),
    )
    db.commit()
    return _session_response(session)


@router.post("/login", response_model=SessionOut)
def login(data: LoginRequest, request: Request, db: DbSession) -> SessionOut:
    ip = client_ip(request)
    account_key = (data.email or "").strip().lower()[:128]

    # Limited by source *and* by the account being attacked, so distributing
    # the source does not defeat the per-account limit.
    limiter.check("login_ip", ip, LOGIN_PER_IP)
    limiter.check("login_account", account_key, LOGIN_PER_ACCOUNT)

    user = auth_service.authenticate(db, email=data.email, password=data.password)

    # A legitimate user who eventually signs in is not held to failed attempts.
    limiter.reset("login_ip", ip, LOGIN_PER_IP)
    limiter.reset("login_account", account_key, LOGIN_PER_ACCOUNT)

    session = auth_service.issue_session(
        db, user, user_agent=request.headers.get("user-agent"), ip_address=ip
    )
    db.commit()
    return _session_response(session)


@router.post("/refresh", response_model=SessionOut)
def refresh(data: RefreshRequest, request: Request, db: DbSession) -> SessionOut:
    """Exchange a refresh token for a new pair.

    Replaying an already-rotated token revokes the whole session family.
    """
    limiter.check("refresh", client_ip(request), TOKEN_REFRESH_PER_IP)

    session = auth_service.rotate_session(
        db,
        refresh_token=data.refresh_token,
        user_agent=request.headers.get("user-agent"),
        ip_address=client_ip(request),
    )
    db.commit()
    return _session_response(session)


@router.post("/logout", response_model=Acknowledged)
def logout(data: RefreshRequest, db: DbSession) -> Acknowledged:
    auth_service.sign_out(db, refresh_token=data.refresh_token)
    db.commit()
    return Acknowledged(message="Signed out.")


@router.get("/me", response_model=MeOut)
def me(user: CurrentUser) -> MeOut:
    return MeOut.model_validate(user)


@router.patch("/me", response_model=MeOut)
def update_me(data: ProfileUpdate, scope: Scope) -> MeOut:
    """Change your own name or the device the platform rings you on."""
    from app.services import human_calls

    user = scope.user
    if data.full_name is not None:
        user.full_name = data.full_name.strip() or None
    touched = {"device", "phone", "sip_uri"} & set(data.model_dump(exclude_unset=True))
    if touched:
        human_calls.set_device(
            user,
            device=data.device if data.device is not None else user.device,
            phone=data.phone if "phone" in touched else user.phone_e164,
            sip=data.sip_uri if "sip_uri" in touched else user.sip_uri,
            region=data.phone_country,
        )
    scope.commit()
    logger.info("profile_updated user_id=%s fields=%s", user.id, sorted(data.model_dump(exclude_unset=True)))
    return MeOut.model_validate(user)


@router.post("/change-password", response_model=Acknowledged)
def change_password(data: ChangePasswordRequest, scope: Scope) -> Acknowledged:
    auth_service.change_password(
        scope.db,
        user=scope.user,
        current=data.current_password,
        new=data.new_password,
    )
    scope.commit()
    return Acknowledged(
        message="Password changed. You have been signed out on other devices."
    )


@router.post("/forgot-password", response_model=Acknowledged)
async def forgot_password(
    data: ForgotPasswordRequest, request: Request, db: DbSession
) -> Acknowledged:
    account_key = (data.email or "").strip().lower()[:128]
    limiter.check("password_reset", account_key, PASSWORD_RESET_PER_ACCOUNT)

    result = auth_service.begin_password_reset(
        db, email=data.email, ip_address=client_ip(request)
    )
    db.commit()

    if result is not None:
        user, token = result
        await email_service.send_password_reset(
            to=user.email,
            link=auth_service.reset_link(token),
            display_name=user.display_name,
        )

    return Acknowledged(message=RESET_ACKNOWLEDGEMENT)


@router.post("/reset-password", response_model=Acknowledged)
def reset_password(data: ResetPasswordRequest, db: DbSession) -> Acknowledged:
    auth_service.complete_password_reset(
        db, token=data.token, new_password=data.new_password
    )
    db.commit()
    return Acknowledged(message="Password updated. Sign in with your new password.")


# ---------------------------------------------------------------- team members
@router.get("/users", response_model=list[UserOut])
def list_users(scope: SupervisorScope) -> list[UserOut]:
    """The team. Readable by supervisors, who assign numbers and transfer
    calls to these people; inviting and deactivating stay admin-only."""
    from app.models.tenancy import User

    users = scope.db.execute(scope.query(User).order_by(User.id)).scalars().all()
    return [UserOut.model_validate(user) for user in users]


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def invite_user(data: InviteUserRequest, scope: AdminScope) -> UserOut:
    """Add someone to this organisation.

    The role is set by an administrator here; a user cannot choose their own.
    """
    user = auth_service.invite_user(
        scope.db,
        tenant_id=scope.tenant_id,
        email=data.email,
        password=data.password,
        full_name=data.full_name,
        role=data.role,
    )
    scope.commit()
    return UserOut.model_validate(user)


@router.post("/users/{user_id}/deactivate", response_model=Acknowledged)
def deactivate_user(user_id: int, scope: AdminScope) -> Acknowledged:
    from app.models.tenancy import User

    if user_id == scope.user_id:
        raise AuthenticationError("You cannot deactivate your own account.")

    user = scope.get(User, user_id, label="User")
    user.is_active = False
    auth_service.revoke_all_sessions(scope.db, user_id=user.id)
    scope.commit()
    return Acknowledged(message=f"{user.display_name} can no longer sign in.")

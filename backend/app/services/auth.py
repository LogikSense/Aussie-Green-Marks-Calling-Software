"""Registration, sign-in, session rotation and password reset.

Two changes of substance over the previous implementation:

* **Refresh tokens rotate within a family.** Each refresh issues a successor
  and marks its predecessor rotated. Presenting an already-rotated token means
  the token was captured and replayed, so the entire family is revoked and the
  session ends everywhere. Previously a stolen refresh token was simply
  accepted.
* **Registration creates an organisation.** The first user of a new tenant is
  its administrator; subsequent users are invited into an existing tenant with
  a role. Previously every account landed in tenant 1 with no role enforcement
  anywhere, which is why one sign-up could read every other customer's data.
"""
from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.errors import AuthenticationError, ConflictError, ValidationError
from app.core.security import (
    create_access_token,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    password_policy_error,
    verify_password,
)
from app.models.auth import PasswordResetToken, RefreshToken
from app.models.enums import Role, TenantStatus
from app.models.tenancy import Tenant, TenantSettings, User

logger = logging.getLogger(__name__)

EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
RESET_TOKEN_TTL_HOURS = 1


@dataclass(frozen=True)
class Session_:
    access_token: str
    refresh_token: str
    expires_in: int
    user: User


def normalise_email(value: str) -> str:
    email = (value or "").strip().lower()
    if not EMAIL_PATTERN.match(email) or len(email) > 255:
        raise ValidationError("That email address does not look right.")
    return email


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:40]
    return f"{base or 'org'}-{secrets.token_hex(3)}"


# ------------------------------------------------------------------- sessions
def issue_session(
    db: Session,
    user: User,
    *,
    user_agent: Optional[str] = None,
    ip_address: Optional[str] = None,
    family_id: Optional[str] = None,
) -> Session_:
    raw_refresh = generate_opaque_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_opaque_token(raw_refresh),
            family_id=family_id or secrets.token_hex(16),
            expires_at=datetime.now(timezone.utc)
            + timedelta(days=settings.refresh_token_expire_days),
            user_agent=(user_agent or "")[:255] or None,
            ip_address=(ip_address or "")[:64] or None,
        )
    )
    user.last_login_at = datetime.now(timezone.utc)
    db.flush()

    return Session_(
        access_token=create_access_token(
            user_id=user.id,
            tenant_id=user.tenant_id,
            role=user.role.value,
            email=user.email,
        ),
        refresh_token=raw_refresh,
        expires_in=settings.jwt_access_expire_minutes * 60,
        user=user,
    )


def rotate_session(
    db: Session,
    *,
    refresh_token: str,
    user_agent: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> Session_:
    """Exchange a refresh token for a new pair.

    A token that has already been rotated is treated as a compromise, not a
    mistake: the whole family is revoked so the attacker and the legitimate
    user are both signed out, and the user notices.
    """
    record = db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == hash_opaque_token(refresh_token))
    ).scalar_one_or_none()
    if record is None:
        raise AuthenticationError("Your session has expired. Sign in again.")

    now = datetime.now(timezone.utc)

    if record.rotated_at is not None:
        revoke_family(db, family_id=record.family_id)
        db.commit()
        logger.warning(
            "refresh_token_replay user_id=%s family=%s", record.user_id, record.family_id
        )
        raise AuthenticationError(
            "This session was signed out for security. Sign in again."
        )

    if record.revoked_at is not None or record.expires_at <= now:
        raise AuthenticationError("Your session has expired. Sign in again.")

    user = db.get(User, record.user_id)
    if user is None or not user.is_active:
        raise AuthenticationError("This account is no longer active.")

    tenant = db.get(Tenant, user.tenant_id)
    if tenant is None or tenant.status is not TenantStatus.ACTIVE:
        raise AuthenticationError("This organisation's access has been suspended.")

    record.rotated_at = now
    return issue_session(
        db, user, user_agent=user_agent, ip_address=ip_address, family_id=record.family_id
    )


def revoke_family(db: Session, *, family_id: str) -> int:
    result = db.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc))
    )
    return int(result.rowcount or 0)


def revoke_all_sessions(db: Session, *, user_id: int) -> int:
    result = db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc))
    )
    return int(result.rowcount or 0)


def sign_out(db: Session, *, refresh_token: str) -> None:
    record = db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == hash_opaque_token(refresh_token))
    ).scalar_one_or_none()
    if record is not None:
        revoke_family(db, family_id=record.family_id)


# --------------------------------------------------------------- registration
def register_organisation(
    db: Session,
    *,
    email: str,
    password: str,
    full_name: Optional[str],
    organisation_name: Optional[str] = None,
) -> User:
    """Create a new organisation with its first administrator."""
    address = normalise_email(email)
    if (problem := password_policy_error(password)) is not None:
        raise ValidationError(problem)

    if db.execute(select(User.id).where(User.email == address)).first() is not None:
        raise ConflictError("An account with that email already exists.")

    name = (organisation_name or "").strip() or _organisation_from(full_name, address)
    tenant = Tenant(name=name[:255], slug=_slugify(name), status=TenantStatus.ACTIVE)
    db.add(tenant)
    db.flush()

    user = User(
        tenant_id=tenant.id,
        email=address,
        password_hash=hash_password(password),
        full_name=(full_name or "").strip() or None,
        role=Role.ADMIN,
        is_active=True,
    )
    db.add(user)
    db.add(TenantSettings(tenant_id=tenant.id))

    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ConflictError("An account with that email already exists.")
    return user


def _organisation_from(full_name: Optional[str], email: str) -> str:
    if full_name and full_name.strip():
        return f"{full_name.strip()}'s organisation"
    domain = email.partition("@")[2].partition(".")[0]
    return domain.capitalize() if domain else "New organisation"


def invite_user(
    db: Session,
    *,
    tenant_id: int,
    email: str,
    password: str,
    full_name: Optional[str],
    role: Role,
) -> User:
    """Add a user to an existing organisation."""
    address = normalise_email(email)
    if (problem := password_policy_error(password)) is not None:
        raise ValidationError(problem)
    if db.execute(select(User.id).where(User.email == address)).first() is not None:
        raise ConflictError("An account with that email already exists.")

    user = User(
        tenant_id=tenant_id,
        email=address,
        password_hash=hash_password(password),
        full_name=(full_name or "").strip() or None,
        role=role,
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


# -------------------------------------------------------------- authenticating
def authenticate(db: Session, *, email: str, password: str) -> User:
    """Verify credentials.

    The same message and the same amount of work for an unknown address as for
    a wrong password, so the response cannot be used to enumerate accounts or
    timed to distinguish the two.
    """
    address = (email or "").strip().lower()
    user = db.execute(select(User).where(User.email == address)).scalar_one_or_none()

    if user is None:
        # Spend the same time hashing that a real verification would.
        verify_password(password, "$2b$12$" + "x" * 53)
        raise AuthenticationError("That email or password is not correct.")

    if not verify_password(password, user.password_hash):
        raise AuthenticationError("That email or password is not correct.")
    if not user.is_active:
        raise AuthenticationError("This account has been disabled.")

    tenant = db.get(Tenant, user.tenant_id)
    if tenant is None or tenant.status is not TenantStatus.ACTIVE:
        raise AuthenticationError("This organisation's access has been suspended.")

    return user


def change_password(db: Session, *, user: User, current: str, new: str) -> None:
    if not verify_password(current, user.password_hash):
        raise AuthenticationError("Your current password is not correct.")
    if (problem := password_policy_error(new)) is not None:
        raise ValidationError(problem)
    user.password_hash = hash_password(new)
    revoke_all_sessions(db, user_id=user.id)
    db.flush()


# ------------------------------------------------------------- password reset
def begin_password_reset(
    db: Session, *, email: str, ip_address: Optional[str] = None
) -> Optional[tuple[User, str]]:
    """Create a reset token, or return None when the address is unknown.

    The caller always reports the same thing to the client, so the endpoint
    cannot be used to discover which addresses have accounts.
    """
    address = (email or "").strip().lower()
    user = db.execute(select(User).where(User.email == address)).scalar_one_or_none()
    if user is None or not user.is_active:
        return None

    raw_token = generate_opaque_token()
    db.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=hash_opaque_token(raw_token),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=RESET_TOKEN_TTL_HOURS),
            requested_ip=(ip_address or "")[:64] or None,
        )
    )
    db.flush()
    return user, raw_token


def complete_password_reset(db: Session, *, token: str, new_password: str) -> User:
    record = db.execute(
        select(PasswordResetToken).where(
            PasswordResetToken.token_hash == hash_opaque_token(token)
        )
    ).scalar_one_or_none()

    now = datetime.now(timezone.utc)
    if record is None or record.used_at is not None or record.expires_at <= now:
        raise ValidationError(
            "That reset link is no longer valid. Request a new one."
        )
    if (problem := password_policy_error(new_password)) is not None:
        raise ValidationError(problem)

    user = db.get(User, record.user_id)
    if user is None:
        raise ValidationError("That reset link is no longer valid. Request a new one.")

    user.password_hash = hash_password(new_password)
    record.used_at = now
    # Any session opened with the old password ends here.
    revoke_all_sessions(db, user_id=user.id)
    db.flush()
    return user


def reset_link(token: str) -> str:
    return f"{settings.frontend_base_url}/reset-password?token={token}"

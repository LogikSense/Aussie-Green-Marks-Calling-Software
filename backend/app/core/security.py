"""Password hashing, token issuance, and encryption of stored third-party credentials."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import bcrypt
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from jose import JWTError, jwt

from app.core.config import settings

# bcrypt hashes at most 72 bytes; anything longer is silently ignored by the
# algorithm, so a long passphrase would collide with its own 72-byte prefix.
# Pre-hashing keeps the full entropy of arbitrarily long passwords.
_BCRYPT_SAFE_BYTES = 72

_ENCRYPTED_PREFIX = "enc:v1:"

TOKEN_TYPE_ACCESS = "access"


class TokenError(Exception):
    """Raised when a token cannot be decoded or is of the wrong type."""


# ----------------------------------------------------------------- passwords
def _password_digest(password: str) -> bytes:
    """Map any password onto exactly 72 bcrypt-safe bytes without truncation."""
    raw = password.encode("utf-8")
    if len(raw) <= _BCRYPT_SAFE_BYTES:
        return raw
    return hashlib.sha256(raw).hexdigest().encode("ascii")  # 64 bytes


def hash_password(password: str) -> str:
    return bcrypt.hashpw(_password_digest(password), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    if not hashed:
        return False
    try:
        return bcrypt.checkpw(_password_digest(plain), hashed.encode("utf-8"))
    except ValueError:
        return False


_PASSWORD_CLASSES = (
    re.compile(r"[a-z]"),
    re.compile(r"[A-Z]"),
    re.compile(r"[0-9]"),
    re.compile(r"[^A-Za-z0-9]"),
)


def password_policy_error(password: str) -> Optional[str]:
    """Return a human-readable reason the password is unacceptable, else None."""
    minimum = settings.password_min_length
    if len(password or "") < minimum:
        return f"Password must be at least {minimum} characters."
    classes = sum(1 for pattern in _PASSWORD_CLASSES if pattern.search(password))
    if classes < 3:
        return (
            "Password must combine at least three of: lowercase, uppercase, "
            "digits, and symbols."
        )
    return None


# -------------------------------------------------------------------- tokens
def create_access_token(*, user_id: int, tenant_id: int, role: str, email: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "tid": tenant_id,
        "role": role,
        "email": email,
        "type": TOKEN_TYPE_ACCESS,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.jwt_access_expire_minutes)).timestamp()),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(
        payload,
        settings.jwt_secret.get_secret_value(),
        algorithm=settings.jwt_algorithm,
    )


def decode_access_token(token: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=[settings.jwt_algorithm],
        )
    except JWTError as exc:
        raise TokenError("Invalid or expired token") from exc
    if payload.get("type") != TOKEN_TYPE_ACCESS:
        raise TokenError("Token is not an access token")
    return payload


def generate_opaque_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_opaque_token(token: str) -> str:
    """Hash bearer-style secrets for storage. Not a password: no salt needed,
    and a constant-time digest keeps lookups indexable."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sign_expiring(scope: str, expires_at: int) -> str:
    """An HMAC over a resource name and an expiry, for links the browser
    opens without a bearer header — an ``<audio>`` element cannot send one."""
    key = settings.jwt_secret.get_secret_value().encode("utf-8")
    return hmac.new(key, f"{scope}:{int(expires_at)}".encode("utf-8"), hashlib.sha256).hexdigest()


def verify_expiring(scope: str, expires_at: int, signature: str, *, now: Optional[int] = None) -> bool:
    import time

    current = int(now if now is not None else time.time())
    if int(expires_at) < current:
        return False
    return hmac.compare_digest(sign_expiring(scope, expires_at), (signature or "").strip().lower())


def constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left or "", right or "")


# ---------------------------------------------------------------- encryption
def _fernet() -> MultiFernet:
    keys = settings.credential_encryption_keys
    if not keys:  # pragma: no cover - configuration validator forbids this
        raise RuntimeError("CREDENTIAL_ENCRYPTION_KEYS is not configured")
    try:
        return MultiFernet([Fernet(key.strip().encode("utf-8")) for key in keys])
    except ValueError as exc:
        raise ValueError(
            "CREDENTIAL_ENCRYPTION_KEYS is not a valid encryption key, so provider "
            "keys cannot be saved. Generate a Fernet key and set it on the server."
        ) from exc


def encrypt_secret(plaintext: Optional[str]) -> str:
    """Encrypt a third-party credential for storage. Empty input stays empty."""
    value = (plaintext or "").strip()
    if not value:
        return ""
    return _ENCRYPTED_PREFIX + _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(stored: Optional[str]) -> str:
    """Decrypt a stored credential.

    Values written before encryption was introduced are returned as-is so the
    platform keeps working through the rollout; the migration re-writes them
    encrypted, after which this branch stops being reached.
    """
    value = (stored or "").strip()
    if not value:
        return ""
    if not value.startswith(_ENCRYPTED_PREFIX):
        return value
    try:
        return _fernet().decrypt(value[len(_ENCRYPTED_PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError(
            "Stored credential could not be decrypted. A CREDENTIAL_ENCRYPTION_KEYS "
            "entry that can decrypt it must remain configured during key rotation."
        ) from exc


def is_encrypted(stored: Optional[str]) -> bool:
    return bool(stored) and str(stored).startswith(_ENCRYPTED_PREFIX)


def mask_secret(plaintext: Optional[str], *, keep: int = 4) -> str:
    """Render a credential for display without disclosing it."""
    value = (plaintext or "").strip()
    if not value:
        return ""
    if len(value) <= keep:
        return "•" * len(value)
    return "•" * max(8, len(value) - keep) + value[-keep:]

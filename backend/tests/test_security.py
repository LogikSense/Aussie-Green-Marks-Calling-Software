"""Password handling, token issuance and credential encryption."""
from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from app.core import security
from app.core.config import settings
from app.core.security import (
    TokenError,
    create_access_token,
    decode_access_token,
    decrypt_secret,
    encrypt_secret,
    hash_opaque_token,
    hash_password,
    is_encrypted,
    mask_secret,
    password_policy_error,
    verify_password,
)


# ----------------------------------------------------------------- passwords
def test_password_round_trip():
    hashed = hash_password("Correct horse battery 9!")
    assert verify_password("Correct horse battery 9!", hashed)
    assert not verify_password("Correct horse battery 9", hashed)


def test_long_passwords_keep_their_entropy_past_72_bytes():
    """bcrypt ignores bytes past 72. Two long passphrases sharing a 72-byte
    prefix must not verify against each other's hash."""
    prefix = "A" * 72
    first = prefix + "-first-tail"
    second = prefix + "-second-tail"

    hashed = hash_password(first)
    assert verify_password(first, hashed)
    assert not verify_password(second, hashed)


def test_verify_password_rejects_garbage_hashes_without_raising():
    assert not verify_password("anything", "")
    assert not verify_password("anything", "not-a-bcrypt-hash")


@pytest.mark.parametrize(
    "password",
    ["short1!A", "alllowercaseletters", "ALLUPPERCASE123", "12345678901234"],
)
def test_weak_passwords_are_refused(password):
    assert password_policy_error(password) is not None


def test_strong_password_is_accepted():
    assert password_policy_error("Thunder-Valley-42") is None


# -------------------------------------------------------------------- tokens
def test_access_token_carries_tenant_and_role():
    token = create_access_token(user_id=7, tenant_id=3, role="supervisor", email="a@b.co")
    payload = decode_access_token(token)
    assert payload["sub"] == "7"
    assert payload["tid"] == 3
    assert payload["role"] == "supervisor"
    assert payload["type"] == "access"


def test_tampered_token_is_rejected():
    token = create_access_token(user_id=1, tenant_id=1, role="agent", email="a@b.co")
    head, body, signature = token.split(".")
    with pytest.raises(TokenError):
        decode_access_token(f"{head}.{body}.{'x' * len(signature)}")


def test_token_signed_with_another_secret_is_rejected():
    from jose import jwt

    forged = jwt.encode(
        {"sub": "1", "tid": 1, "role": "admin", "type": "access", "exp": 9_999_999_999},
        "a-different-secret-that-is-at-least-32-chars",
        algorithm="HS256",
    )
    with pytest.raises(TokenError):
        decode_access_token(forged)


def test_opaque_token_hash_is_stable_and_not_the_token():
    token = security.generate_opaque_token()
    assert hash_opaque_token(token) == hash_opaque_token(token)
    assert token not in hash_opaque_token(token)
    assert len(hash_opaque_token(token)) == 64


# ---------------------------------------------------------------- encryption
def test_credentials_round_trip_through_encryption():
    plaintext = "sk-live-abc123def456"
    stored = encrypt_secret(plaintext)

    assert stored != plaintext
    assert plaintext not in stored
    assert is_encrypted(stored)
    assert decrypt_secret(stored) == plaintext


def test_empty_credentials_stay_empty():
    assert encrypt_secret("") == ""
    assert encrypt_secret(None) == ""
    assert decrypt_secret("") == ""


def test_encryption_is_not_deterministic():
    """Two encryptions of the same value must differ, or the ciphertext leaks
    which tenants share a credential."""
    assert encrypt_secret("same-value") != encrypt_secret("same-value")


def test_plaintext_written_before_rollout_is_still_readable():
    assert decrypt_secret("legacy-plaintext-key") == "legacy-plaintext-key"


def test_key_rotation_can_read_values_written_with_the_previous_key():
    old_key = Fernet.generate_key().decode()
    new_key = Fernet.generate_key().decode()

    original = settings.credential_encryption_keys
    try:
        settings.credential_encryption_keys = [old_key]
        stored = encrypt_secret("rotating-secret")

        # New key first, old key retained: existing values must stay readable.
        settings.credential_encryption_keys = [new_key, old_key]
        assert decrypt_secret(stored) == "rotating-secret"

        # Re-encryption uses the new primary key.
        rewritten = encrypt_secret("rotating-secret")
        settings.credential_encryption_keys = [new_key]
        assert decrypt_secret(rewritten) == "rotating-secret"
    finally:
        settings.credential_encryption_keys = original


def test_undecryptable_value_fails_loudly_rather_than_returning_junk():
    original = settings.credential_encryption_keys
    try:
        settings.credential_encryption_keys = [Fernet.generate_key().decode()]
        stored = encrypt_secret("secret")
        settings.credential_encryption_keys = [Fernet.generate_key().decode()]
        with pytest.raises(RuntimeError):
            decrypt_secret(stored)
    finally:
        settings.credential_encryption_keys = original


def test_masking_never_reveals_the_credential():
    masked = mask_secret("sk-live-abcdef123456")
    assert masked.endswith("3456")
    assert "abcdef" not in masked
    assert mask_secret("") == ""

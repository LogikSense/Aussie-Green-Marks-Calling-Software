"""Inbound webhook authentication.

Every provider callback is an unauthenticated public endpoint until its
signature is checked. The old ``/api/twilio/voice`` handler checked nothing, so
anyone who learned the URL could drive call control on the platform's carrier
account; the SignalWire handlers accepted an optional ``?token=`` query
parameter, which is a shared secret in a URL — logged by every proxy on the
path and not bound to the request body.

Each verifier here binds the signature to the exact bytes received. Comparisons
are constant-time, and a missing signing secret is a hard failure, never a
bypass: an endpoint that cannot verify must not accept.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from typing import Mapping, Optional
from urllib.parse import urlparse, urlunparse

from app.core.config import settings
from app.core.errors import AuthenticationError

logger = logging.getLogger(__name__)


class WebhookVerificationError(AuthenticationError):
    code = "invalid_signature"


def _reject(provider: str, reason: str) -> "WebhookVerificationError":
    logger.warning("webhook_rejected provider=%s reason=%s", provider, reason)
    return WebhookVerificationError("This request could not be verified.")


def canonical_url(request_url: str, *, forwarded_proto: Optional[str] = None) -> str:
    """The URL the provider signed.

    Behind a TLS-terminating proxy the application sees ``http://`` while the
    provider signed ``https://``. Signature validation fails unless the scheme
    is restored from the forwarding header, which is the usual cause of
    "signature invalid" in a correct deployment.
    """
    parsed = urlparse(request_url)
    scheme = (forwarded_proto or parsed.scheme or "https").split(",")[0].strip()
    if settings.public_base_url:
        public = urlparse(settings.public_base_url)
        return urlunparse(
            (public.scheme, public.netloc, parsed.path, parsed.params, parsed.query, "")
        )
    return urlunparse((scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, ""))


# ------------------------------------------------------------------- Twilio
def verify_twilio(
    *,
    url: str,
    form_params: Mapping[str, str],
    signature: Optional[str],
    body: bytes = b"",
) -> None:
    """Validate ``X-Twilio-Signature``.

    Twilio signs the full URL concatenated with the sorted form parameters,
    HMAC-SHA1 under the account auth token. For a JSON body it signs the URL
    plus the body's SHA-256, carried in a ``bodySHA256`` query parameter.
    """
    auth_token = settings.twilio_auth_token.get_secret_value()
    if not auth_token:
        raise _reject("twilio", "no_auth_token_configured")
    if not signature:
        raise _reject("twilio", "missing_signature")

    payload = url
    if form_params:
        for key in sorted(form_params):
            payload += f"{key}{form_params[key]}"
    elif body:
        digest = hashlib.sha256(body).hexdigest()
        if f"bodySHA256={digest}" not in url:
            raise _reject("twilio", "body_digest_mismatch")

    expected = base64.b64encode(
        hmac.new(auth_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")

    if not hmac.compare_digest(expected, signature.strip()):
        raise _reject("twilio", "signature_mismatch")


# -------------------------------------------------------------- SignalWire
def verify_signalwire(
    *,
    url: str,
    form_params: Mapping[str, str],
    signature: Optional[str],
    body: bytes = b"",
) -> None:
    """Validate a SignalWire compatibility-API signature.

    SignalWire implements Twilio's scheme against the Space signing key, so the
    construction is shared; only the secret differs.
    """
    signing_key = settings.signalwire_signing_key.get_secret_value()
    if not signing_key:
        raise _reject("signalwire", "no_signing_key_configured")
    if not signature:
        raise _reject("signalwire", "missing_signature")

    payload = url
    for key in sorted(form_params):
        payload += f"{key}{form_params[key]}"

    expected = base64.b64encode(
        hmac.new(signing_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")

    if not hmac.compare_digest(expected, signature.strip()):
        raise _reject("signalwire", "signature_mismatch")


def verify_signalwire_json(*, signature: Optional[str], body: bytes) -> None:
    """Validate a SignalWire Calling-API (JSON) callback.

    These carry an HMAC-SHA256 of the raw body under the signing key.
    """
    signing_key = settings.signalwire_signing_key.get_secret_value()
    if not signing_key:
        raise _reject("signalwire", "no_signing_key_configured")
    if not signature:
        raise _reject("signalwire", "missing_signature")

    expected = hmac.new(signing_key.encode("utf-8"), body, hashlib.sha256).hexdigest()
    supplied = signature.strip().lower().removeprefix("sha256=")
    if not hmac.compare_digest(expected, supplied):
        raise _reject("signalwire", "signature_mismatch")


# ------------------------------------------------------------------- Telnyx
def verify_telnyx(
    *,
    signature: Optional[str],
    timestamp: Optional[str],
    body: bytes,
    public_key: str,
    tolerance_seconds: int = 300,
) -> None:
    """Validate ``telnyx-signature-ed25519`` over ``timestamp|body``.

    Telnyx signs with Ed25519 rather than an HMAC, so the verifying material is
    a public key and the signature cannot be forged even by someone who has
    read the platform's configuration.
    """
    import time

    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not public_key:
        raise _reject("telnyx", "no_public_key_configured")
    if not signature or not timestamp:
        raise _reject("telnyx", "missing_signature")

    try:
        age = abs(time.time() - int(timestamp))
    except (TypeError, ValueError):
        raise _reject("telnyx", "bad_timestamp")
    if age > tolerance_seconds:
        raise _reject("telnyx", "timestamp_outside_tolerance")

    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key))
        key.verify(base64.b64decode(signature), f"{timestamp}|".encode("utf-8") + body)
    except (InvalidSignature, ValueError, TypeError):
        raise _reject("telnyx", "signature_mismatch")


# ----------------------------------------------------------------- Chatwoot
def verify_chatwoot(
    *,
    signature: Optional[str],
    timestamp: Optional[str],
    body: bytes,
    secret: str,
    tolerance_seconds: int = 300,
) -> None:
    """Validate ``X-Chatwoot-Signature`` over ``timestamp.body``.

    Chatwoot signs each delivery as ``sha256=<hex>``: an HMAC-SHA256, keyed
    with the webhook's secret, of the Unix timestamp it sends in
    ``X-Chatwoot-Timestamp``, a dot, and the raw JSON body. The timestamp is
    part of the signed material, so a captured delivery cannot be replayed
    once it is older than the tolerance.

    The secret is per-tenant, because each organisation connects its own
    Chatwoot account.
    """
    import time

    if not secret:
        raise _reject("chatwoot", "no_secret_configured")
    if not signature or not timestamp:
        raise _reject("chatwoot", "missing_signature")

    try:
        age = abs(time.time() - int(timestamp))
    except (TypeError, ValueError):
        raise _reject("chatwoot", "bad_timestamp")
    if age > tolerance_seconds:
        raise _reject("chatwoot", "timestamp_outside_tolerance")

    expected = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256
    ).hexdigest()
    provided = signature.strip().lower()
    if provided.startswith("sha256="):
        provided = provided[len("sha256="):]
    if not hmac.compare_digest(expected, provided):
        raise _reject("chatwoot", "signature_mismatch")


# --------------------------------------------------------------- Vapi (ours)
def verify_vapi(*, signature: Optional[str], body: bytes, secret: str) -> None:
    """Validate the shared secret a tenant configures on their Vapi server URL.

    Vapi sends a configured header verbatim rather than signing the body, so
    this is a bearer comparison — constant-time, and only as strong as the
    secret. It is still meaningfully better than the previous state, where the
    webhook accepted anything and updated call records from it.
    """
    if not secret:
        raise _reject("vapi", "no_secret_configured")
    if not signature:
        raise _reject("vapi", "missing_signature")
    if not hmac.compare_digest(secret, signature.strip()):
        raise _reject("vapi", "secret_mismatch")

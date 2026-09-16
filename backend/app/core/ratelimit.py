"""Rate limiting.

Backed by Redis when ``REDIS_URL`` is set, so the limit is shared across every
API instance; without Redis the limiter degrades to a per-process counter and
says so at startup, because a per-process limit on a horizontally scaled
service is not a limit.

The algorithm is a fixed window with an atomic INCR/EXPIRE pair — one round
trip, no race between the read and the write, and no Lua script to keep in sync
with the code.

Limits are applied to the surfaces an attacker actually targets: credential
endpoints (by IP *and* by the identifier being attacked, so distributing the
source does not help), and any endpoint that spends money.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import Request

from app.core.config import settings
from app.core.errors import RateLimitedError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Limit:
    """``requests`` allowed per ``window_seconds``."""

    requests: int
    window_seconds: int

    @property
    def key_suffix(self) -> str:
        return f"{self.requests}p{self.window_seconds}"


# Credential surfaces: slow enough to make guessing impractical, generous
# enough that a person who mistypes a password twice is not locked out.
LOGIN_PER_IP = Limit(requests=10, window_seconds=300)
LOGIN_PER_ACCOUNT = Limit(requests=5, window_seconds=300)
REGISTER_PER_IP = Limit(requests=5, window_seconds=3600)
PASSWORD_RESET_PER_ACCOUNT = Limit(requests=3, window_seconds=3600)
TOKEN_REFRESH_PER_IP = Limit(requests=60, window_seconds=300)

# Money-spending surfaces, per tenant.
DIAL_PER_TENANT = Limit(requests=120, window_seconds=60)
NUMBER_PURCHASE_PER_TENANT = Limit(requests=10, window_seconds=3600)

# General API ceiling, per authenticated tenant.
API_PER_TENANT = Limit(requests=1200, window_seconds=60)

# Carriers that publish their own per-account quota. Held a little under the
# stated ceiling so a browsing screen cannot spend the whole minute and make
# the organisation's next *purchase* fail with the carrier's 429 — our refusal
# is recoverable and says so; theirs arrives mid-transaction.
CRAZYTEL_PER_TENANT = Limit(requests=50, window_seconds=60)


class _InProcessCounter:
    """Fallback store. Correct for a single process, useless across many."""

    def __init__(self) -> None:
        self._counts: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def incr(self, key: str, window_seconds: int) -> int:
        now = time.monotonic()
        with self._lock:
            count, expires_at = self._counts.get(key, (0, 0.0))
            if now >= expires_at:
                count, expires_at = 0, now + window_seconds
            count += 1
            self._counts[key] = (count, expires_at)
            if len(self._counts) > 50_000:  # bound memory on a hostile workload
                self._counts = {
                    stored_key: value
                    for stored_key, value in self._counts.items()
                    if value[1] > now
                }
            return count

    def reset(self, key: str) -> None:
        with self._lock:
            self._counts.pop(key, None)


class RateLimiter:
    def __init__(self) -> None:
        self._redis = None
        self._fallback = _InProcessCounter()
        self._warned = False
        if settings.redis_url:
            try:
                import redis

                self._redis = redis.Redis.from_url(
                    settings.redis_url, decode_responses=True, socket_timeout=1.0
                )
                self._redis.ping()
            except Exception as exc:  # pragma: no cover - depends on deployment
                logger.error("rate_limit_redis_unavailable error=%s", exc)
                self._redis = None

    @property
    def is_shared(self) -> bool:
        return self._redis is not None

    def check(self, bucket: str, identifier: str, limit: Limit) -> None:
        """Count one request against a bucket, raising when the limit is passed."""
        if not settings.rate_limit_enabled:
            return

        window = int(time.time() // limit.window_seconds)
        key = f"rl:{bucket}:{limit.key_suffix}:{identifier}:{window}"

        count = self._incr(key, limit.window_seconds)
        if count > limit.requests:
            retry_after = limit.window_seconds - int(time.time() % limit.window_seconds)
            logger.warning("rate_limited bucket=%s identifier=%s", bucket, _redact(identifier))
            raise RateLimitedError(
                "Too many requests. Wait a moment and try again.",
                retry_after=max(1, retry_after),
            )

    def reset(self, bucket: str, identifier: str, limit: Limit) -> None:
        """Clear a bucket after a successful attempt, so a user who eventually
        signs in correctly is not held to the failed count."""
        if not settings.rate_limit_enabled:
            return
        window = int(time.time() // limit.window_seconds)
        key = f"rl:{bucket}:{limit.key_suffix}:{identifier}:{window}"
        if self._redis is not None:
            try:
                self._redis.delete(key)
                return
            except Exception:  # pragma: no cover
                pass
        self._fallback.reset(key)

    def _incr(self, key: str, window_seconds: int) -> int:
        if self._redis is not None:
            try:
                pipe = self._redis.pipeline()
                pipe.incr(key)
                pipe.expire(key, window_seconds)
                return int(pipe.execute()[0])
            except Exception as exc:  # pragma: no cover - depends on deployment
                logger.error("rate_limit_redis_error error=%s", exc)
                self._redis = None

        if not self._warned:
            self._warned = True
            logger.warning(
                "rate_limit_degraded: counting per process. Set REDIS_URL so the "
                "limit is shared across instances."
            )
        return self._fallback.incr(key, window_seconds)


limiter = RateLimiter()


def client_ip(request: Request) -> str:
    """Best-known client address.

    ``X-Forwarded-For`` is honoured only for its left-most entry and only
    because this service runs behind a proxy that sets it; a direct client can
    forge the header, which is why account-keyed limits exist alongside
    IP-keyed ones rather than instead of them.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "unknown")[:64]


def _redact(identifier: str) -> str:
    if "@" in identifier:
        name, _, domain = identifier.partition("@")
        return f"{name[:2]}***@{domain}"
    return identifier

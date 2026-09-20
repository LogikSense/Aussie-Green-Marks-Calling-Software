"""Outbound HTTP for tenant-supplied destinations.

Any URL that a *tenant* can set — a contact-source endpoint, an outbound
webhook — is fetched through :func:`fetch`, never through a bare httpx call.
Without this the server will follow a URL a caller chose, which reaches cloud
instance metadata, internal admin panels and anything else on the private
network that the database and the API can see.

Three controls, all of which must pass:

1. An explicit host allowlist. Empty means deny, so a misconfigured deployment
   fails closed rather than open.
2. DNS resolution is performed here, and every resolved address is checked
   against private, loopback, link-local and reserved ranges. Checking the
   hostname alone is defeated by a name that resolves to 127.0.0.1.
3. Redirects are followed manually so each hop is re-validated. A permitted
   host that 302s to ``http://169.254.169.254`` would otherwise walk straight
   past the first two controls.

Calls to *our own* providers (Vapi, Twilio, SignalWire, Telnyx) do not go
through this module: those hosts are fixed in code, not chosen by a tenant.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlparse, urlunparse

import httpx

from app.core.config import settings
from app.core.errors import AppError, ValidationError

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 3
ALLOWED_SCHEMES = ("https", "http")
ALLOWED_PORTS = frozenset({80, 443, 8080, 8443})


class EgressBlockedError(AppError):
    """The request was refused before it left the process."""

    status_code = 400
    code = "egress_blocked"


@dataclass(frozen=True)
class FetchResult:
    status_code: int
    headers: Mapping[str, str]
    text: str
    url: str

    def json(self) -> Any:
        import json as _json

        try:
            return _json.loads(self.text)
        except ValueError as exc:
            raise ValidationError(
                "The endpoint did not return JSON."
            ) from exc


def _is_public_address(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return not (
        parsed.is_private
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
        # Carrier-grade NAT and IPv4-mapped IPv6 both reach private space.
        or parsed in ipaddress.ip_network("100.64.0.0/10")
        or (isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None)
    )


def _host_is_allowed(host: str) -> bool:
    """Exact host match, or a subdomain of an allowlisted parent."""
    candidate = host.lower().rstrip(".")
    for allowed in settings.outbound_http_allowed_hosts:
        if candidate == allowed or candidate.endswith(f".{allowed}"):
            return True
    return False


def _resolve(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise EgressBlockedError(f"The hostname {host} could not be resolved.") from exc
    return sorted({info[4][0] for info in infos})


def public_ipv4_addresses(host: str) -> list[str]:
    """The public IPv4 addresses a hostname resolves to.

    Used where a peer needs numeric addresses rather than a name — a voice
    engine's inbound SIP gateway, which matches incoming INVITEs by source IP.
    Private results are dropped: a carrier whose SIP host resolved to private
    space could never reach a cloud engine, and offering the address would
    only produce a gateway that never matches.
    """
    return [
        address
        for address in _resolve(host)
        if ":" not in address and _is_public_address(address)
    ]


def validate_url(raw_url: str) -> str:
    """Check a tenant-supplied URL, returning it normalised.

    Raises :class:`EgressBlockedError` with a message that tells the operator
    how to permit the host, rather than failing silently.
    """
    url = (raw_url or "").strip()
    if not url:
        raise ValidationError("No URL was supplied.")

    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise EgressBlockedError("Only http and https URLs can be called.")
    if not parsed.hostname:
        raise EgressBlockedError("The URL has no hostname.")
    if parsed.port is not None and parsed.port not in ALLOWED_PORTS:
        raise EgressBlockedError(
            f"Port {parsed.port} is not permitted for outbound requests."
        )
    if parsed.username or parsed.password:
        raise EgressBlockedError("Credentials embedded in the URL are not accepted.")

    host = parsed.hostname.lower()
    if not settings.outbound_http_allowed_hosts:
        raise EgressBlockedError(
            "Outbound requests to external endpoints are disabled. An "
            "administrator must add the host to OUTBOUND_HTTP_ALLOWED_HOSTS."
        )
    if not _host_is_allowed(host):
        raise EgressBlockedError(
            f"{host} is not on the outbound allowlist. An administrator must "
            "add it to OUTBOUND_HTTP_ALLOWED_HOSTS before this endpoint can be called."
        )

    for address in _resolve(host):
        if not _is_public_address(address):
            logger.warning("egress_blocked host=%s resolved_to_private_address", host)
            raise EgressBlockedError(
                f"{host} resolves to an internal address and cannot be called."
            )

    return urlunparse(parsed)


async def fetch(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Mapping[str, str]] = None,
    params: Optional[Mapping[str, Any]] = None,
    json_body: Optional[Any] = None,
    content: Optional[bytes] = None,
    timeout: Optional[float] = None,
) -> FetchResult:
    """Perform a validated outbound request, re-checking every redirect hop.

    ``content`` sends exact bytes. A signed webhook must sign what is sent,
    and re-serialising JSON on the way out would change the bytes.
    """
    current = validate_url(url)
    request_timeout = timeout or settings.outbound_http_timeout_seconds

    async with httpx.AsyncClient(
        timeout=request_timeout,
        follow_redirects=False,
        limits=httpx.Limits(max_connections=10),
    ) as client:
        for hop in range(MAX_REDIRECTS + 1):
            response = await client.request(
                method,
                current,
                headers=dict(headers or {}),
                params=dict(params or {}),
                json=json_body,
                content=content,
            )

            if response.is_redirect and hop < MAX_REDIRECTS:
                location = response.headers.get("location")
                if not location:
                    break
                current = validate_url(httpx.URL(current).join(location).human_repr())
                # Only the initial method survives a redirect for non-GET verbs
                # in practice; follow as GET, matching browser behaviour.
                method = "GET"
                json_body = None
                content = None
                continue

            if response.is_redirect:
                raise EgressBlockedError("The endpoint redirected too many times.")

            body = response.content[: settings.outbound_http_max_bytes]
            return FetchResult(
                status_code=response.status_code,
                headers=dict(response.headers),
                text=body.decode(response.encoding or "utf-8", errors="replace"),
                url=str(response.url),
            )

    raise EgressBlockedError("The endpoint could not be reached.")


def describe_allowlist() -> Iterable[str]:
    return tuple(settings.outbound_http_allowed_hosts)

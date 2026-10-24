"""Chatwoot integration.

FAB-05 in the audit: the inbox screen rendered three hardcoded conversations
and its reply button POSTed to Chatwoot using the fake local id, so a reply
either failed or landed in an unrelated real conversation — and the UI showed
it as sent either way.

This module talks to the tenant's own Chatwoot account. Conversations, contacts
and messages come from the API; nothing is synthesised. When an organisation
has not connected Chatwoot, callers get an explicit "not configured" error and
the UI shows a connect prompt rather than invented data.

The Chatwoot URL is tenant-supplied, so every request goes through the egress
guard in :mod:`app.core.http`: the host must be on the deployment's allowlist
and must resolve to a public address. Without that, an administrator could
point "Chatwoot" at the cloud metadata service or an internal panel and read
the reply through the inbox.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ProviderError, ProviderNotConfiguredError, ValidationError
from app.core.http import fetch, validate_url as validate_egress_url
from app.core.phone import normalise_phone
from app.core.security import decrypt_secret
from app.models.crm import Customer
from app.models.tenancy import TenantSettings
from app.services import contacts as contact_service

logger = logging.getLogger(__name__)

PROVIDER_LABEL = "Chatwoot"
DEFAULT_TIMEOUT = 20.0


@dataclass(frozen=True)
class ChatwootConfig:
    base_url: str
    account_id: str
    access_token: str

    @property
    def is_complete(self) -> bool:
        return bool(self.base_url and self.account_id and self.access_token)


@dataclass(frozen=True)
class Conversation:
    id: int
    status: str
    channel: str
    contact_name: str
    contact_phone: Optional[str]
    contact_email: Optional[str]
    last_message: Optional[str]
    last_activity_at: Optional[datetime]
    unread_count: int
    #: Set when the contact matches one of ours, so the UI can link through to
    #: the call history rather than showing an unconnected chat.
    customer_id: Optional[int] = None


@dataclass(frozen=True)
class Message:
    id: int
    content: str
    #: "contact", "agent" or "bot" — derived from Chatwoot's own fields, never
    #: guessed, so an automated reply is not presented as a person's.
    author: str
    author_name: Optional[str]
    created_at: Optional[datetime]
    private: bool = False


def load_config(db: Session, tenant_id: int) -> ChatwootConfig:
    row = db.execute(
        select(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        return ChatwootConfig("", "", "")
    return ChatwootConfig(
        base_url=(row.chatwoot_url or "").rstrip("/"),
        account_id=(row.chatwoot_account_id or "").strip(),
        access_token=decrypt_secret(row.chatwoot_access_token),
    )


def require_config(db: Session, tenant_id: int) -> ChatwootConfig:
    config = load_config(db, tenant_id)
    if not config.is_complete:
        raise ProviderNotConfiguredError(
            "Chatwoot is not connected. Add your Chatwoot URL, account ID and "
            "access token under Settings to use the shared inbox.",
            provider=PROVIDER_LABEL,
        )
    return config


def validate_base_url(url: str) -> str:
    """Chatwoot is self-hostable, so the host cannot be fixed in code.

    It must still be an https origin: the access token is sent on every request
    as a header, and over http it would cross the internet in clear text. The
    host is then held to the same egress rules as any other tenant-supplied
    URL, checked at save time so a host the deployment will not call is a
    visible error now rather than a failing inbox later.
    """
    candidate = (url or "").strip().rstrip("/")
    parsed = urlparse(candidate)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValidationError("The Chatwoot URL must be a full https address.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValidationError(
            "The Chatwoot URL should be the origin only, such as https://app.chatwoot.com."
        )
    validate_egress_url(candidate)
    return candidate


class ChatwootClient:
    def __init__(self, config: ChatwootConfig, *, timeout: float = DEFAULT_TIMEOUT):
        self._config = config
        self._timeout = timeout

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "api_access_token": self._config.access_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _url(self, path: str) -> str:
        return f"{self._config.base_url}/api/v1/accounts/{self._config.account_id}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[Any] = None,
    ) -> Any:
        try:
            response = await fetch(
                self._url(path),
                method=method,
                headers=self._headers,
                params=params,
                json_body=json,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                "Could not reach Chatwoot. Check the URL under Settings.",
                provider=PROVIDER_LABEL,
                upstream=str(exc),
            ) from exc

        if response.status_code in (401, 403):
            raise ProviderError(
                "Chatwoot rejected the access token. Generate a new one and save "
                "it under Settings.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:300],
            )
        if response.status_code == 404:
            raise ProviderError(
                "Chatwoot could not find that account or conversation.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:300],
            )
        if response.status_code >= 400:
            raise ProviderError(
                "Chatwoot rejected the request.",
                provider=PROVIDER_LABEL,
                upstream=response.text[:500],
            )
        if not response.text:
            return {}
        try:
            return response.json()
        except ValueError:
            return {}

    # ---------------------------------------------------------- conversations
    async def list_conversations(
        self, *, status: str = "open", page: int = 1
    ) -> list[Conversation]:
        payload = await self._request(
            "GET", "/conversations", params={"status": status, "page": page}
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        items = (data or {}).get("payload", []) if isinstance(data, dict) else []
        return [_conversation(item) for item in items if isinstance(item, dict)]

    async def fetch_messages(self, conversation_id: int) -> list[Message]:
        payload = await self._request("GET", f"/conversations/{conversation_id}/messages")
        items = payload.get("payload", []) if isinstance(payload, dict) else []
        return [_message(item) for item in items if isinstance(item, dict)]

    async def send_message(
        self, conversation_id: int, *, content: str, private: bool = False
    ) -> Message:
        text = (content or "").strip()
        if not text:
            raise ValidationError("The message is empty.")
        payload = await self._request(
            "POST",
            f"/conversations/{conversation_id}/messages",
            json={"content": text, "message_type": "outgoing", "private": private},
        )
        return _message(payload if isinstance(payload, dict) else {})

    async def verify(self) -> dict:
        """Confirm the credentials work, for the Settings "test connection" action."""
        payload = await self._request("GET", "/conversations", params={"page": 1})
        meta = (payload.get("data") or {}).get("meta", {}) if isinstance(payload, dict) else {}
        return {
            "connected": True,
            "open_conversations": meta.get("mine_count", 0) + meta.get("unassigned_count", 0),
        }


# ------------------------------------------------------------------- mapping
def _conversation(item: dict) -> Conversation:
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    sender = meta.get("sender") if isinstance(meta.get("sender"), dict) else {}
    last = item.get("last_non_activity_message")
    last_content = last.get("content") if isinstance(last, dict) else None

    return Conversation(
        id=int(item.get("id", 0)),
        status=str(item.get("status") or "open"),
        channel=_channel(meta),
        contact_name=str(sender.get("name") or "Unknown contact"),
        contact_phone=sender.get("phone_number"),
        contact_email=sender.get("email"),
        last_message=last_content,
        last_activity_at=_timestamp(item.get("timestamp")),
        unread_count=int(item.get("unread_count") or 0),
    )


def _channel(meta: dict) -> str:
    """Normalise Chatwoot's inbox class into a channel the UI labels.

    Chatwoot reports the inbox class (``Channel::Whatsapp``,
    ``Channel::FacebookPage``, ``Channel::WebWidget`` ...) under the
    conversation's ``meta``. Returns "other" for an unrecognised inbox rather
    than defaulting to a plausible-looking one; mislabelling WhatsApp as web
    chat would mislead an agent about what the customer sees.
    """
    raw = str(meta.get("channel") or "").lower()
    if "whatsapp" in raw:
        return "whatsapp"
    if "facebook" in raw or "messenger" in raw:
        return "messenger"
    if "instagram" in raw:
        return "instagram"
    if "twilio" in raw or "sms" in raw:
        return "sms"
    if "email" in raw:
        return "email"
    if "webwidget" in raw or "website" in raw:
        return "web"
    return "other"


def _message(item: dict) -> Message:
    sender = item.get("sender") if isinstance(item.get("sender"), dict) else {}
    message_type = item.get("message_type")

    # Chatwoot: 0 incoming, 1 outgoing, 2 activity, 3 template.
    if message_type == 0:
        author = "contact"
    elif sender.get("type") == "agent_bot" or item.get("content_type") == "input_csat":
        author = "bot"
    else:
        author = "agent"

    return Message(
        id=int(item.get("id", 0)),
        content=str(item.get("content") or ""),
        author=author,
        author_name=sender.get("name"),
        created_at=_timestamp(item.get("created_at")),
        private=bool(item.get("private")),
    )


def _timestamp(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


# ------------------------------------------------------------- contact linking
def link_conversations_to_contacts(
    db: Session, *, tenant_id: int, conversations: list[Conversation]
) -> list[Conversation]:
    """Attach our contact id where the phone number matches one we hold."""
    numbers = {
        normalised
        for conversation in conversations
        if (normalised := _e164(conversation.contact_phone))
    }
    if not numbers:
        return conversations

    matches = {
        customer.phone_e164: customer.id
        for customer in db.execute(
            select(Customer).where(
                Customer.tenant_id == tenant_id, Customer.phone_e164.in_(numbers)
            )
        ).scalars()
    }

    return [
        Conversation(**{**conversation.__dict__, "customer_id": matches.get(_e164(conversation.contact_phone))})
        for conversation in conversations
    ]


def _e164(phone: Optional[str]) -> Optional[str]:
    if not phone:
        return None
    parsed = normalise_phone(phone)
    return parsed.e164


def upsert_contact_from_webhook(
    db: Session, *, tenant_id: int, contact: dict
) -> Optional[Customer]:
    """Create or update a contact from a Chatwoot ``contact_*`` event.

    ``contact`` is the event payload itself: Chatwoot puts the contact's
    fields (``id``, ``name``, ``phone_number``, ``email``) at the top level.

    A contact without a phone number is not a calling contact and is left in
    Chatwoot. One with a number we already hold — from an import or an inbound
    call — is enriched rather than duplicated, so the inbox and the call
    history keep pointing at the same person. Scoped to the tenant that owns
    the Chatwoot account, which the previous handler did not do: it wrote
    contacts with no tenant at all.
    """
    phone = _e164(contact.get("phone_number"))
    chatwoot_id = contact.get("id")
    if not phone or chatwoot_id is None:
        return None

    external_id = f"chatwoot-{chatwoot_id}"
    existing = db.execute(
        select(Customer).where(
            Customer.tenant_id == tenant_id, Customer.external_id == external_id
        )
    ).scalar_one_or_none()
    if existing is None:
        existing = contact_service.find_or_create_by_phone(
            db, tenant_id=tenant_id, phone_e164=phone
        )
        if existing.source == "inbound" or existing.external_id.startswith("inbound-"):
            # A placeholder made for an unknown caller: Chatwoot's record is
            # the better reference for it.
            existing.external_id = external_id
            existing.source = "chatwoot"

    # Chatwoot is the record of truth for a contact it owns; for one that came
    # from an import it only fills what is blank, never overwrites.
    chatwoot_owned = existing.external_id == external_id
    name = str(contact.get("name") or "").strip()
    first, _, last = name.partition(" ")
    if first and (chatwoot_owned or existing.first_name in ("", "Unknown")):
        existing.first_name, existing.last_name = first, last
    email = contact.get("email")
    if email and (chatwoot_owned or not existing.email):
        existing.email = email
    db.flush()
    return existing

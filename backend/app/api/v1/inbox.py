"""Shared inbox, backed by the organisation's own Chatwoot account.

FAB-05: the previous screen rendered three hardcoded conversations and its
reply button POSTed to Chatwoot using the fake local id.

When Chatwoot is not connected these endpoints return 503 with an explicit
message, and the UI shows a connect prompt. That is the honest answer: an
inbox with no inbox behind it has nothing to show.
"""
from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Query

from app.core.deps import Scope
from app.schemas.models import (
    ConversationMessageOut,
    ConversationOut,
    SendMessageRequest,
)
from app.services import chatwoot as chatwoot_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inbox", tags=["inbox"])


def _client(scope: Scope) -> chatwoot_service.ChatwootClient:
    return chatwoot_service.ChatwootClient(
        chatwoot_service.require_config(scope.db, scope.tenant_id)
    )


@router.get("/conversations", response_model=list[ConversationOut])
async def list_conversations(
    scope: Scope,
    status: Literal["open", "resolved", "pending", "all"] = "open",
    page: Annotated[int, Query(ge=1, le=100)] = 1,
) -> list[ConversationOut]:
    """Real conversations from Chatwoot, linked to our contacts where they match."""
    conversations = await _client(scope).list_conversations(status=status, page=page)
    linked = chatwoot_service.link_conversations_to_contacts(
        scope.db, tenant_id=scope.tenant_id, conversations=conversations
    )
    return [ConversationOut.model_validate(item.__dict__) for item in linked]


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=list[ConversationMessageOut],
)
async def list_messages(
    conversation_id: int, scope: Scope
) -> list[ConversationMessageOut]:
    messages = await _client(scope).fetch_messages(conversation_id)
    return [ConversationMessageOut.model_validate(item.__dict__) for item in messages]


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=ConversationMessageOut,
)
async def send_message(
    conversation_id: int, data: SendMessageRequest, scope: Scope
) -> ConversationMessageOut:
    """Reply to a conversation.

    The response is the message Chatwoot actually stored. The previous screen
    appended the text to a local array whether or not the request succeeded, so
    an agent saw "sent" for a message that was never delivered.
    """
    message = await _client(scope).send_message(
        conversation_id, content=data.content, private=data.private
    )
    logger.info(
        "inbox_message_sent tenant_id=%s conversation_id=%s", scope.tenant_id, conversation_id
    )
    return ConversationMessageOut.model_validate(message.__dict__)

"""Shared sidebar context builder for standalone Chats and Notebooks."""

import asyncio
from typing import Any

from llm_proxy.models import ChatConversation, NotebookRecord
from llm_proxy.protocols import DatabaseProtocol


async def build_sidebar_context(
    db: DatabaseProtocol,
    *,
    active_conversation: ChatConversation | None = None,
    active_notebook: NotebookRecord | None = None,
    chat_limit: int = 50,
    chat_query: str = "",
) -> dict[str, Any]:
    """Assemble standalone conversations and Notebooks for #sidebar-chats."""
    resolved_limit = max(1, min(500, chat_limit))
    cleaned_q = chat_query.strip()
    conversations, all_notebooks = await asyncio.gather(
        db.list_conversations(
            limit=resolved_limit + 1,
            query=cleaned_q or None,
            standalone_only=True,
        ),
        db.list_notebooks(),
    )
    chat_has_more = len(conversations) > resolved_limit
    conversations = conversations[:resolved_limit]

    if cleaned_q:
        q_lower = cleaned_q.lower()
        notebooks = [nb for nb in all_notebooks if q_lower in nb.title.lower()]
    else:
        notebooks = all_notebooks

    return {
        "conversations": conversations,
        "chat_limit": resolved_limit,
        "chat_query": cleaned_q,
        "chat_has_more": chat_has_more,
        "notebooks": notebooks,
        "active_conversation": active_conversation,
        "active_notebook": active_notebook,
    }

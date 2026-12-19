"""Shared sidebar context builder for standalone Chats and Notebooks."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from llm_proxy.models import ChatConversation, NotebookRecord
from llm_proxy.protocols import DatabaseProtocol


def group_conversations_by_recency(
    conversations: list[ChatConversation],
    *,
    now: datetime | None = None,
) -> list[tuple[str, list[ChatConversation]]]:
    """Bucket standalone conversations into Today, This Week, and Older (newest first)."""
    ref = now or datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    else:
        ref = ref.astimezone(UTC)
    today = ref.date()
    week_cutoff = today - timedelta(days=7)

    def _to_utc(conv: ChatConversation) -> datetime:
        ts = conv.updated_at or conv.created_at
        return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)

    ordered = sorted(conversations, key=_to_utc, reverse=True)
    buckets: dict[str, list[ChatConversation]] = {
        "Today": [],
        "This Week": [],
        "Older": [],
    }
    for conv in ordered:
        conv_date = _to_utc(conv).date()
        if conv_date >= today:
            buckets["Today"].append(conv)
        elif conv_date >= week_cutoff:
            buckets["This Week"].append(conv)
        else:
            buckets["Older"].append(conv)
    return [(label, items) for label, items in buckets.items() if items]


async def build_sidebar_context(
    db: DatabaseProtocol,
    *,
    active_conversation: ChatConversation | None = None,
    active_notebook: NotebookRecord | None = None,
    active_workspace_id: int | None = None,
    notebook_conversations: list[ChatConversation] | None = None,
    workspace_conversations: list[ChatConversation] | None = None,
    notebook_sources: list[Any] | None = None,
    notebook_notes: list[Any] | None = None,
    all_notebooks: list[NotebookRecord] | None = None,
    chat_limit: int = 50,
    chat_query: str = "",
) -> dict[str, Any]:
    """Assemble standalone conversations, active-notebook tree, active-project chats, and Notebooks/Projects for #sidebar-chats."""
    resolved_limit = max(1, min(500, chat_limit))
    cleaned_q = chat_query.strip()
    need_nb_convs = active_notebook is not None and notebook_conversations is None
    need_ws_convs = (
        active_workspace_id is not None and workspace_conversations is None
    )
    need_nb_sources = active_notebook is not None and notebook_sources is None
    need_nb_notes = active_notebook is not None and notebook_notes is None
    coros: list[Any] = [
        db.list_conversations(
            limit=resolved_limit + 1,
            query=cleaned_q or None,
            standalone_only=True,
        )
    ]
    if all_notebooks is None:
        coros.append(db.list_notebooks())
    has_list_workspaces = hasattr(db, "list_workspaces")
    if has_list_workspaces:
        coros.append(db.list_workspaces())  # type: ignore[attr-defined]
    if need_nb_convs:
        assert active_notebook is not None
        coros.append(
            db.list_conversations(
                limit=50,
                notebook_id=active_notebook.id,
                query=cleaned_q or None,
            )
        )
    if need_ws_convs:
        assert active_workspace_id is not None
        coros.append(
            db.list_conversations(
                limit=50,
                workspace_id=active_workspace_id,
                query=cleaned_q or None,
            )
        )
    if need_nb_sources:
        assert active_notebook is not None
        coros.append(db.list_notebook_sources(active_notebook.id))
    if need_nb_notes:
        assert active_notebook is not None
        coros.append(db.list_notebook_notes(active_notebook.id))
    results = await asyncio.gather(*coros)
    idx = 0
    conversations = results[idx]
    idx += 1
    if all_notebooks is None:
        fetched_notebooks = results[idx]
        idx += 1
    else:
        fetched_notebooks = all_notebooks
    if has_list_workspaces:
        fetched_workspaces = results[idx]
        idx += 1
    else:
        fetched_workspaces = []
    if need_nb_convs:
        resolved_nb_convs = results[idx]
        idx += 1
    else:
        resolved_nb_convs = (
            list(notebook_conversations)
            if active_notebook is not None and notebook_conversations is not None
            else []
        )
    if need_ws_convs:
        resolved_ws_convs = results[idx]
        idx += 1
    else:
        resolved_ws_convs = (
            list(workspace_conversations)
            if active_workspace_id is not None and workspace_conversations is not None
            else []
        )
    if need_nb_sources:
        resolved_nb_sources = results[idx]
        idx += 1
    else:
        resolved_nb_sources = (
            list(notebook_sources)
            if active_notebook is not None and notebook_sources is not None
            else []
        )
    if need_nb_notes:
        resolved_nb_notes = results[idx]
        idx += 1
    else:
        resolved_nb_notes = (
            list(notebook_notes)
            if active_notebook is not None and notebook_notes is not None
            else []
        )
    chat_has_more = len(conversations) > resolved_limit
    conversations = conversations[:resolved_limit]

    if cleaned_q:
        q_lower = cleaned_q.lower()
        notebooks = [nb for nb in fetched_notebooks if q_lower in nb.title.lower()]
        workspaces = [ws for ws in fetched_workspaces if q_lower in ws.name.lower()]
    else:
        notebooks = fetched_notebooks
        workspaces = fetched_workspaces

    return {
        "conversations": conversations,
        "conversation_groups": group_conversations_by_recency(conversations),
        "chat_limit": resolved_limit,
        "chat_query": cleaned_q,
        "chat_has_more": chat_has_more,
        "notebooks": notebooks,
        "workspaces": workspaces,
        "active_workspace_id": active_workspace_id,
        "workspace_conversations": resolved_ws_convs,
        "notebook_conversations": resolved_nb_convs,
        "notebook_sources": resolved_nb_sources,
        "notebook_notes": resolved_nb_notes,
        "active_conversation": active_conversation,
        "active_notebook": active_notebook,
    }

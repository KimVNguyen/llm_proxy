"""PostgreSQL repository methods for persistent chat conversations and messages."""

from typing import Any

from psycopg.types.json import Jsonb

from llm_proxy.db.schema import (
    _CHAT_CONV_COLUMNS,
    _CHAT_MSG_COLUMNS,
    _row_to_chat_conversation,
    _row_to_chat_message,
)
from llm_proxy.models import (
    ChatConversation,
    ChatMessage,
    NotebookNotFoundError,
    sanitize_model_name,
)


class ChatRepositoryMixin:
    """Async repository methods for llm_chat_conversations and llm_chat_messages."""

    def _require_pool(self) -> Any:
        raise NotImplementedError

    async def create_conversation(
        self,
        *,
        title: str = "New Chat",
        model: str = "",
        system_prompt: str = "",
        temperature: float = 0.7,
        notebook_id: int | None = None,
        workspace_id: int | None = None,
    ) -> ChatConversation:
        """Create and persist a new chat conversation."""
        sql = f"""
        INSERT INTO llm_chat_conversations (
            title, model, system_prompt, temperature, notebook_id, workspace_id
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING {_CHAT_CONV_COLUMNS}
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    sql,
                    (
                        title.strip() or "New Chat",
                        sanitize_model_name(model),
                        system_prompt,
                        temperature,
                        notebook_id,
                        workspace_id,
                    ),
                )
                row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise RuntimeError("Failed to create conversation")
        return _row_to_chat_conversation(row)

    async def list_conversations(
        self,
        limit: int = 50,
        offset: int = 0,
        query: str | None = None,
        notebook_id: int | None = None,
        workspace_id: int | None = None,
        standalone_only: bool = False,
    ) -> list[ChatConversation]:
        """List recent chat conversations ordered by most recently updated."""
        cleaned_q = (query or "").strip()
        where_parts: list[str] = []
        param_list: list[Any] = []
        if notebook_id is not None:
            where_parts.append("notebook_id = %s")
            param_list.append(notebook_id)
        elif workspace_id is not None:
            where_parts.append("workspace_id = %s")
            param_list.append(workspace_id)
        elif standalone_only:
            where_parts.append("notebook_id IS NULL AND workspace_id IS NULL")
        if cleaned_q:
            where_parts.append("title ILIKE %s")
            param_list.append(f"%{cleaned_q}%")
        where_sql = f"WHERE {' AND '.join(where_parts)} " if where_parts else ""
        sql = (
            f"SELECT {_CHAT_CONV_COLUMNS} FROM llm_chat_conversations "
            f"{where_sql}"
            "ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s"
        )
        param_list.extend([limit, offset])
        params = tuple(param_list)
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
        return [_row_to_chat_conversation(row) for row in rows]

    async def get_conversation(self, conversation_id: int) -> ChatConversation | None:
        """Fetch a single chat conversation by ID."""
        sql = f"SELECT {_CHAT_CONV_COLUMNS} FROM llm_chat_conversations WHERE id = %s"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (conversation_id,))
            row = await cur.fetchone()
        return _row_to_chat_conversation(row) if row is not None else None

    async def update_conversation(
        self,
        conversation_id: int,
        *,
        title: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        temperature: float | None = None,
        summary: str | None = None,
        summary_through_message_id: int | None = None,
    ) -> ChatConversation | None:
        """Update conversation metadata, harness parameters, or rolling summary."""
        sets: list[str] = ["updated_at = NOW()"]
        params: list[Any] = []
        if title is not None:
            sets.append("title = %s")
            params.append(title.strip() or "New Chat")
        if model is not None:
            sets.append("model = %s")
            params.append(sanitize_model_name(model))
        if system_prompt is not None:
            sets.append("system_prompt = %s")
            params.append(system_prompt)
        if temperature is not None:
            sets.append("temperature = %s")
            params.append(float(temperature))
        if summary is not None:
            sets.append("summary = %s")
            params.append(summary)
        if summary_through_message_id is not None:
            sets.append("summary_through_message_id = %s")
            params.append(int(summary_through_message_id))
        params.append(conversation_id)
        sql = (
            f"UPDATE llm_chat_conversations SET {', '.join(sets)} "
            f"WHERE id = %s RETURNING {_CHAT_CONV_COLUMNS}"
        )
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, tuple(params))
                row = await cur.fetchone()
            await conn.commit()
        return _row_to_chat_conversation(row) if row is not None else None

    async def set_conversation_notebook(
        self,
        conversation_id: int,
        notebook_id: int | None,
    ) -> ChatConversation | None:
        """Assign a conversation to a Notebook, or detach it to standalone when None."""
        sql = (
            "UPDATE llm_chat_conversations "
            f"SET notebook_id = %s, updated_at = NOW() WHERE id = %s RETURNING {_CHAT_CONV_COLUMNS}"
        )
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                if notebook_id is not None:
                    await cur.execute(
                        "SELECT 1 FROM llm_notebooks WHERE id = %s",
                        (notebook_id,),
                    )
                    if await cur.fetchone() is None:
                        raise NotebookNotFoundError(f"Notebook {notebook_id} not found")
                await cur.execute(sql, (notebook_id, conversation_id))
                row = await cur.fetchone()
            await conn.commit()
        return _row_to_chat_conversation(row) if row is not None else None

    async def delete_conversation(self, conversation_id: int) -> bool:
        """Delete a chat conversation and its messages."""
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM llm_chat_conversations WHERE id = %s",
                    (conversation_id,),
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def add_chat_message(
        self,
        conversation_id: int,
        *,
        role: str,
        content: str,
        reasoning: str = "",
        status: str = "completed",
        model: str = "",
        node_name: str = "",
        segments: list[dict[str, str]] | None = None,
    ) -> ChatMessage:
        """Append a message to a chat conversation and bump updated_at."""
        sql = f"""
        INSERT INTO llm_chat_messages (
            conversation_id, role, content, reasoning, status, model, node_name, segments
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING {_CHAT_MSG_COLUMNS}
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    sql,
                    (
                        conversation_id,
                        role,
                        content,
                        reasoning,
                        status,
                        sanitize_model_name(model),
                        node_name,
                        Jsonb(segments or []),
                    ),
                )
                row = await cur.fetchone()
                await cur.execute(
                    "UPDATE llm_chat_conversations SET updated_at = NOW() WHERE id = %s",
                    (conversation_id,),
                )
            await conn.commit()
        if row is None:
            raise RuntimeError("Failed to add chat message")
        return _row_to_chat_message(row)

    async def get_chat_message(self, message_id: int) -> ChatMessage | None:
        """Fetch a single chat message by ID."""
        sql = f"SELECT {_CHAT_MSG_COLUMNS} FROM llm_chat_messages WHERE id = %s"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (message_id,))
            row = await cur.fetchone()
        return _row_to_chat_message(row) if row is not None else None

    async def update_chat_message(
        self,
        message_id: int,
        *,
        content: str | None = None,
        reasoning: str | None = None,
        status: str | None = None,
        model: str | None = None,
        node_name: str | None = None,
        segments: list[dict[str, str]] | None = None,
        metrics_text: str | None = None,
    ) -> ChatMessage | None:
        """Update an existing chat message's content, reasoning, or status."""
        sets: list[str] = []
        params: list[Any] = []
        if content is not None:
            sets.append("content = %s")
            params.append(content)
        if reasoning is not None:
            sets.append("reasoning = %s")
            params.append(reasoning)
        if status is not None:
            sets.append("status = %s")
            params.append(status)
        if model is not None:
            sets.append("model = %s")
            params.append(model)
        if node_name is not None:
            sets.append("node_name = %s")
            params.append(node_name)
        if segments is not None:
            sets.append("segments = %s")
            params.append(Jsonb(segments))
        if metrics_text is not None:
            sets.append("metrics_text = %s")
            params.append(metrics_text)
        if not sets:
            return await self.get_chat_message(message_id)
        params.append(message_id)
        sql = (
            f"UPDATE llm_chat_messages SET {', '.join(sets)} "
            f"WHERE id = %s RETURNING {_CHAT_MSG_COLUMNS}"
        )
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, tuple(params))
                row = await cur.fetchone()
            await conn.commit()
        return _row_to_chat_message(row) if row is not None else None

    async def list_chat_messages(self, conversation_id: int) -> list[ChatMessage]:
        """List all messages for a conversation in chronological order."""
        sql = (
            f"SELECT {_CHAT_MSG_COLUMNS} FROM llm_chat_messages "
            "WHERE conversation_id = %s ORDER BY id ASC"
        )
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (conversation_id,))
            rows = await cur.fetchall()
        return [_row_to_chat_message(row) for row in rows]

    async def delete_chat_message(self, message_id: int) -> bool:
        """Delete a single chat message by ID."""
        sql = "DELETE FROM llm_chat_messages WHERE id = %s"
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (message_id,))
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def delete_chat_messages_from(
        self,
        conversation_id: int,
        from_message_id: int,
        *,
        inclusive: bool = True,
    ) -> int:
        """Delete messages in a conversation from a message ID onward."""
        op = ">=" if inclusive else ">"
        sql = f"DELETE FROM llm_chat_messages WHERE conversation_id = %s AND id {op} %s"
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (conversation_id, from_message_id))
                deleted = cur.rowcount
            await conn.commit()
        return deleted

    async def mark_stale_streaming_messages_stopped(self) -> int:
        """Mark any leftover streaming assistant messages as stopped on startup."""
        sql = """
        WITH updated AS (
            UPDATE llm_chat_messages
            SET status = 'stopped'
            WHERE status = 'streaming'
            RETURNING 1
        )
        SELECT COUNT(*) FROM updated
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql)
                row = await cur.fetchone()
            await conn.commit()
        return int(row[0]) if row is not None else 0

"""PostgreSQL repository methods for Notebooks, Sources, Chunks, and Notes."""

import hashlib
from typing import Any

from llm_proxy.db.schema import (
    _NOTEBOOK_CHUNK_COLUMNS,
    _NOTEBOOK_NOTE_COLUMNS,
    _NOTEBOOK_SOURCE_COLUMNS,
    _row_to_notebook,
    _row_to_notebook_chunk,
    _row_to_notebook_note,
    _row_to_notebook_source,
)
from llm_proxy.models import (
    NotebookChunkingMode,
    NotebookChunkInput,
    NotebookChunkRecord,
    NotebookIndexingStatus,
    NotebookNoteCreateRequest,
    NotebookNoteRecord,
    NotebookNotFoundError,
    NotebookRecord,
    NotebookSourceCreateRequest,
    NotebookSourceNotFoundError,
    NotebookSourceRecord,
    NotebookUpsertRequest,
)


def _format_pgvector(vec: list[float]) -> str:
    return "[" + ",".join(f"{float(v):.8g}" for v in vec) + "]"


async def _insert_notebook_chunks_bulk(
    cur: Any,
    notebook_id: int,
    source_id: int,
    chunks: list[NotebookChunkInput],
    *,
    include_context_summary: bool = False,
) -> None:
    """Insert all chunks for a source in a single multi-row parameterized query."""
    if not chunks:
        return
    if include_context_summary:
        row_ph = "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        cols = (
            "notebook_id, source_id, chunk_index, title, content, "
            "context_summary, heading_path, token_count, start_char, end_char"
        )
    else:
        row_ph = "(%s, %s, %s, %s, %s, %s, %s, %s, %s)"
        cols = (
            "notebook_id, source_id, chunk_index, title, content, "
            "heading_path, token_count, start_char, end_char"
        )
    placeholders = ", ".join([row_ph] * len(chunks))
    params: list[Any] = []
    for idx, chunk in enumerate(chunks):
        c_tokens = (
            chunk.token_count
            if chunk.token_count > 0
            else max(1, (len(chunk.content) + 3) // 4)
        )
        if include_context_summary:
            params.extend(
                (
                    notebook_id,
                    source_id,
                    idx,
                    chunk.title,
                    chunk.content,
                    chunk.context_summary,
                    chunk.heading_path,
                    c_tokens,
                    chunk.start_char,
                    chunk.end_char,
                )
            )
        else:
            params.extend(
                (
                    notebook_id,
                    source_id,
                    idx,
                    chunk.title,
                    chunk.content,
                    chunk.heading_path,
                    c_tokens,
                    chunk.start_char,
                    chunk.end_char,
                )
            )
    await cur.execute(
        f"INSERT INTO llm_notebook_chunks ({cols}) VALUES {placeholders}",
        tuple(params),
    )


class NotebooksRepositoryMixin:
    """Async repository methods for llm_notebooks, sources, chunks, and notes."""

    def _require_pool(self) -> Any:
        raise NotImplementedError

    async def create_notebook(self, payload: NotebookUpsertRequest) -> NotebookRecord:
        """Create a new Notebook workspace."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO llm_notebooks (title, description, updated_at)
                    VALUES (%s, %s, NOW())
                    RETURNING id
                    """,
                    (payload.title, payload.description.strip()),
                )
                row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        nb = await self.get_notebook(int(row[0]))
        assert nb is not None
        return nb

    async def update_notebook(
        self,
        notebook_id: int,
        payload: NotebookUpsertRequest,
    ) -> NotebookRecord | None:
        """Update an existing Notebook title or description."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE llm_notebooks
                    SET title = %s, description = %s, updated_at = NOW()
                    WHERE id = %s
                    """,
                    (payload.title, payload.description.strip(), notebook_id),
                )
                updated = cur.rowcount > 0
            await conn.commit()
        return await self.get_notebook(notebook_id) if updated else None

    async def get_notebook(self, notebook_id: int) -> NotebookRecord | None:
        """Fetch a Notebook by ID with source and note counts."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT n.id, n.title, n.description,
                       (SELECT COUNT(*) FROM llm_notebook_sources s WHERE s.notebook_id = n.id),
                       (SELECT COUNT(*) FROM llm_notebook_notes nt WHERE nt.notebook_id = n.id),
                       n.created_at, n.updated_at
                FROM llm_notebooks n
                WHERE n.id = %s
                """,
                (notebook_id,),
            )
            row = await cur.fetchone()
        return _row_to_notebook(row) if row else None

    async def list_notebooks(self) -> list[NotebookRecord]:
        """List all Notebooks ordered by most recently updated."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT n.id, n.title, n.description,
                       COALESCE(s.cnt, 0) AS source_count,
                       COALESCE(nt.cnt, 0) AS note_count,
                       n.created_at, n.updated_at
                FROM llm_notebooks n
                LEFT JOIN (
                    SELECT notebook_id, COUNT(*) AS cnt
                    FROM llm_notebook_sources
                    GROUP BY notebook_id
                ) s ON s.notebook_id = n.id
                LEFT JOIN (
                    SELECT notebook_id, COUNT(*) AS cnt
                    FROM llm_notebook_notes
                    GROUP BY notebook_id
                ) nt ON nt.notebook_id = n.id
                ORDER BY n.updated_at DESC, n.id DESC
                """
            )
            rows = await cur.fetchall()
        return [_row_to_notebook(row) for row in rows]

    async def delete_notebook(self, notebook_id: int) -> bool:
        """Delete a Notebook, cascade sources/notes, and detach linked chats back to standalone."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE llm_chat_conversations SET notebook_id = NULL WHERE notebook_id = %s",
                    (notebook_id,),
                )
                await cur.execute(
                    "DELETE FROM llm_notebooks WHERE id = %s", (notebook_id,)
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def add_notebook_source(
        self,
        notebook_id: int,
        payload: NotebookSourceCreateRequest,
    ) -> NotebookSourceRecord:
        """Add or deduplicate/update a source document and index its RAG chunks."""
        from llm_proxy.notebooks_rag import build_structural_chunks

        pool = self._require_pool()
        chunks = build_structural_chunks(payload.title, payload.content)
        content_sha = hashlib.sha256(payload.content.encode("utf-8")).hexdigest()
        token_count = max(1, (len(payload.content) + 3) // 4)
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM llm_notebooks WHERE id = %s", (notebook_id,)
                )
                if await cur.fetchone() is None:
                    raise NotebookNotFoundError(f"Unknown notebook: {notebook_id}")

                existing_id: int | None = None
                if payload.origin_conversation_id is not None:
                    await cur.execute(
                        """
                        SELECT id FROM llm_notebook_sources
                        WHERE notebook_id = %s AND origin_conversation_id = %s
                        ORDER BY id ASC LIMIT 1
                        """,
                        (notebook_id, payload.origin_conversation_id),
                    )
                    existing_row = await cur.fetchone()
                    if existing_row is not None:
                        existing_id = int(existing_row[0])

                if existing_id is None:
                    await cur.execute(
                        """
                        SELECT id FROM llm_notebook_sources
                        WHERE notebook_id = %s AND content_sha256 = %s
                        ORDER BY id ASC LIMIT 1
                        """,
                        (notebook_id, content_sha),
                    )
                    dup_row = await cur.fetchone()
                    if dup_row is not None:
                        dup_id = int(dup_row[0])
                        await conn.commit()
                        existing = await self.get_notebook_source(notebook_id, dup_id)
                        if existing is not None:
                            return existing

                if existing_id is not None:
                    source_id = existing_id
                    await cur.execute(
                        """
                        UPDATE llm_notebook_sources
                        SET title = %s, content = %s, enabled = %s,
                            content_sha256 = %s, token_count = %s,
                            chunking_mode = 'structural', indexing_status = 'ready_fast'
                        WHERE id = %s AND notebook_id = %s
                        """,
                        (
                            payload.title,
                            payload.content,
                            payload.enabled,
                            content_sha,
                            token_count,
                            source_id,
                            notebook_id,
                        ),
                    )
                    await cur.execute(
                        "DELETE FROM llm_notebook_chunks WHERE notebook_id = %s AND source_id = %s",
                        (notebook_id, source_id),
                    )
                else:
                    await cur.execute(
                        """
                        INSERT INTO llm_notebook_sources (
                            notebook_id, title, source_type, content, enabled,
                            content_sha256, token_count, chunking_mode, indexing_status,
                            origin_conversation_id
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, 'structural', 'ready_fast', %s)
                        RETURNING id
                        """,
                        (
                            notebook_id,
                            payload.title,
                            payload.source_type,
                            payload.content,
                            payload.enabled,
                            content_sha,
                            token_count,
                            payload.origin_conversation_id,
                        ),
                    )
                    src_row = await cur.fetchone()
                    assert src_row is not None
                    source_id = int(src_row[0])

                await _insert_notebook_chunks_bulk(
                    cur, notebook_id, source_id, chunks, include_context_summary=False
                )
                await cur.execute(
                    "UPDATE llm_notebooks SET updated_at = NOW() WHERE id = %s",
                    (notebook_id,),
                )
            await conn.commit()

        saved = await self.get_notebook_source(notebook_id, source_id)
        if saved is not None:
            return saved
        raise RuntimeError("Failed to reload created notebook source")

    async def get_notebook_source(
        self,
        notebook_id: int,
        source_id: int,
    ) -> NotebookSourceRecord | None:
        """Fetch a single source belonging to a Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_NOTEBOOK_SOURCE_COLUMNS}
                FROM llm_notebook_sources s
                WHERE s.notebook_id = %s AND s.id = %s
                """,
                (notebook_id, source_id),
            )
            row = await cur.fetchone()
        return _row_to_notebook_source(row) if row is not None else None

    async def list_notebook_sources(
        self, notebook_id: int
    ) -> list[NotebookSourceRecord]:
        """List all sources belonging to a Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_NOTEBOOK_SOURCE_COLUMNS}
                FROM llm_notebook_sources s
                WHERE s.notebook_id = %s
                ORDER BY s.id ASC
                """,
                (notebook_id,),
            )
            rows = await cur.fetchall()
        return [_row_to_notebook_source(row) for row in rows]

    async def set_notebook_source_enabled(
        self,
        notebook_id: int,
        source_id: int,
        enabled: bool,
    ) -> NotebookSourceRecord | None:
        """Enable or disable a source for RAG inside its Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE llm_notebook_sources
                    SET enabled = %s
                    WHERE notebook_id = %s AND id = %s
                    """,
                    (enabled, notebook_id, source_id),
                )
                updated = cur.rowcount > 0
            await conn.commit()
        if not updated:
            return None
        return await self.get_notebook_source(notebook_id, source_id)

    async def set_notebook_source_indexing_status(
        self,
        notebook_id: int,
        source_id: int,
        indexing_status: NotebookIndexingStatus,
    ) -> NotebookSourceRecord | None:
        """Update the indexing status of a Notebook source."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE llm_notebook_sources
                    SET indexing_status = %s
                    WHERE notebook_id = %s AND id = %s
                    """,
                    (indexing_status, notebook_id, source_id),
                )
                updated = cur.rowcount > 0
            await conn.commit()
        return (
            await self.get_notebook_source(notebook_id, source_id) if updated else None
        )

    async def list_failed_notebook_sources(
        self, *, limit: int = 20
    ) -> list[tuple[int, int]]:
        """Return bounded (notebook_id, source_id) pairs whose indexing landed in failed/fallback."""
        pool = self._require_pool()
        bounded = max(1, min(100, limit))
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT notebook_id, id
                FROM llm_notebook_sources
                WHERE indexing_status = 'failed'
                ORDER BY id ASC
                LIMIT %s
                """,
                (bounded,),
            )
            rows = await cur.fetchall()
        return [(int(row[0]), int(row[1])) for row in rows]

    async def update_notebook_source(
        self,
        notebook_id: int,
        source_id: int,
        *,
        title: str | None = None,
        content: str | None = None,
        enabled: bool | None = None,
    ) -> NotebookSourceRecord | None:
        """Update a Notebook source's title, content, or enabled flag and re-chunk when text changes."""
        from llm_proxy.notebooks_rag import build_structural_chunks

        existing = await self.get_notebook_source(notebook_id, source_id)
        if existing is None:
            return None

        new_title = title.strip()[:120] if title is not None else existing.title
        new_content = content.strip() if content is not None else existing.content
        if not new_title or not new_content:
            raise ValueError("Source title and content cannot be empty")
        new_enabled = enabled if enabled is not None else existing.enabled
        text_changed = (new_title != existing.title) or (
            new_content != existing.content
        )

        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                if text_changed:
                    content_sha = hashlib.sha256(
                        new_content.encode("utf-8")
                    ).hexdigest()
                    token_count = max(1, (len(new_content) + 3) // 4)
                    chunks = build_structural_chunks(new_title, new_content)
                    await cur.execute(
                        """
                        UPDATE llm_notebook_sources
                        SET title = %s, content = %s, enabled = %s,
                            content_sha256 = %s, token_count = %s,
                            chunking_mode = 'structural', indexing_status = 'ready_fast'
                        WHERE notebook_id = %s AND id = %s
                        """,
                        (
                            new_title,
                            new_content,
                            new_enabled,
                            content_sha,
                            token_count,
                            notebook_id,
                            source_id,
                        ),
                    )
                    await cur.execute(
                        "DELETE FROM llm_notebook_chunks WHERE notebook_id = %s AND source_id = %s",
                        (notebook_id, source_id),
                    )
                    await _insert_notebook_chunks_bulk(
                        cur,
                        notebook_id,
                        source_id,
                        chunks,
                        include_context_summary=False,
                    )
                else:
                    await cur.execute(
                        """
                        UPDATE llm_notebook_sources
                        SET enabled = %s
                        WHERE notebook_id = %s AND id = %s
                        """,
                        (new_enabled, notebook_id, source_id),
                    )
                await cur.execute(
                    "UPDATE llm_notebooks SET updated_at = NOW() WHERE id = %s",
                    (notebook_id,),
                )
            await conn.commit()
        return await self.get_notebook_source(notebook_id, source_id)

    async def replace_notebook_chunks(
        self,
        notebook_id: int,
        source_id: int,
        chunks: list[NotebookChunkInput],
        *,
        chunking_mode: NotebookChunkingMode,
        indexing_status: NotebookIndexingStatus,
    ) -> list[NotebookChunkRecord]:
        """Atomically replace all chunks for a source and update its chunking/indexing state."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM llm_notebook_sources WHERE notebook_id = %s AND id = %s",
                    (notebook_id, source_id),
                )
                if await cur.fetchone() is None:
                    raise NotebookSourceNotFoundError(
                        f"Unknown notebook source: {notebook_id}:{source_id}"
                    )
                await cur.execute(
                    "DELETE FROM llm_notebook_chunks WHERE notebook_id = %s AND source_id = %s",
                    (notebook_id, source_id),
                )
                await _insert_notebook_chunks_bulk(
                    cur, notebook_id, source_id, chunks, include_context_summary=True
                )
                await cur.execute(
                    """
                    UPDATE llm_notebook_sources
                    SET chunking_mode = %s, indexing_status = %s
                    WHERE notebook_id = %s AND id = %s
                    """,
                    (chunking_mode, indexing_status, notebook_id, source_id),
                )
            await conn.commit()
        return await self.list_notebook_chunks(notebook_id, source_id=source_id)

    async def delete_notebook_source(self, notebook_id: int, source_id: int) -> bool:
        """Delete a source and its indexed chunks from a Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM llm_notebook_sources WHERE notebook_id = %s AND id = %s",
                    (notebook_id, source_id),
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def list_notebook_chunks(
        self,
        notebook_id: int,
        *,
        source_id: int | None = None,
    ) -> list[NotebookChunkRecord]:
        """List indexed RAG chunks for a Notebook (optionally filtered by source_id)."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            if source_id is not None:
                await cur.execute(
                    f"""
                    SELECT {_NOTEBOOK_CHUNK_COLUMNS}
                    FROM llm_notebook_chunks
                    WHERE notebook_id = %s AND source_id = %s
                    ORDER BY chunk_index ASC, id ASC
                    """,
                    (notebook_id, source_id),
                )
            else:
                await cur.execute(
                    f"""
                    SELECT {_NOTEBOOK_CHUNK_COLUMNS}
                    FROM llm_notebook_chunks
                    WHERE notebook_id = %s
                    ORDER BY source_id ASC, chunk_index ASC, id ASC
                    """,
                    (notebook_id,),
                )
            rows = await cur.fetchall()
        return [_row_to_notebook_chunk(row) for row in rows]

    async def set_notebook_chunk_embedding(
        self, chunk_id: int, embedding: list[float]
    ) -> None:
        """Persist an embedding vector for a Notebook chunk."""
        await self.set_notebook_chunk_embeddings_batch([(chunk_id, embedding)])

    async def count_notebook_source_embeddings(
        self,
        notebook_id: int,
        source_id: int,
    ) -> tuple[int, int]:
        """Return ``(total_chunks, embedded_chunks)`` for a Notebook source."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT COUNT(*)::int, COUNT(embedding)::int
                FROM llm_notebook_chunks
                WHERE notebook_id = %s AND source_id = %s
                """,
                (notebook_id, source_id),
            )
            row = await cur.fetchone()
        if row is None:
            return 0, 0
        return int(row[0] or 0), int(row[1] or 0)

    async def set_notebook_chunk_embeddings_batch(
        self,
        items: list[tuple[int, list[float]]],
    ) -> None:
        """Persist embedding vectors for multiple Notebook chunks in one statement."""
        if not items:
            return
        placeholders = ", ".join(["(%s::bigint, %s)"] * len(items))
        params: list[Any] = []
        for chunk_id, embedding in items:
            params.extend((int(chunk_id), _format_pgvector(embedding)))
        sql = f"""
        UPDATE llm_notebook_chunks AS c
        SET embedding = v.emb::vector
        FROM (VALUES {placeholders}) AS v(id, emb)
        WHERE c.id = v.id
        """
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, tuple(params))
            await conn.commit()

    async def search_notebook_chunks_lexical(
        self,
        notebook_id: int,
        query: str,
        *,
        limit: int = 20,
    ) -> list[tuple[NotebookChunkRecord, float]]:
        """Rank chunks from enabled sources in a Notebook using PostgreSQL tsvector."""
        if not query.strip():
            return []
        bounded_query = query.strip()[:1000]
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_NOTEBOOK_CHUNK_COLUMNS},
                       ts_rank_cd(
                           ch.search_tsv || to_tsvector('english', coalesce(ch.context_summary, '')),
                           websearch_to_tsquery('english', %s)
                       ) AS rank
                FROM llm_notebook_chunks ch
                WHERE ch.notebook_id = %s
                  AND EXISTS (
                      SELECT 1 FROM llm_notebook_sources s
                      WHERE s.id = ch.source_id AND s.enabled = TRUE
                  )
                  AND (
                      ch.search_tsv @@ websearch_to_tsquery('english', %s)
                      OR to_tsvector('english', coalesce(ch.context_summary, ''))
                         @@ websearch_to_tsquery('english', %s)
                  )
                ORDER BY rank DESC, ch.source_id ASC, ch.chunk_index ASC
                LIMIT %s
                """,
                (
                    bounded_query,
                    notebook_id,
                    bounded_query,
                    bounded_query,
                    max(1, limit),
                ),
            )
            rows = await cur.fetchall()
        return [
            (_row_to_notebook_chunk(row[:12]), float(row[12] or 0.0)) for row in rows
        ]

    async def search_notebook_chunks_vector(
        self,
        notebook_id: int,
        query_embedding: list[float],
        *,
        limit: int = 30,
    ) -> list[tuple[NotebookChunkRecord, float]]:
        """Rank chunks from enabled sources in a Notebook using pgvector cosine similarity."""
        if not query_embedding:
            return []
        vec_lit = _format_pgvector(query_embedding)
        dims = len(query_embedding)
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_NOTEBOOK_CHUNK_COLUMNS},
                       (1.0 - (ch.embedding <=> %s::vector)) AS similarity
                FROM llm_notebook_chunks ch
                WHERE ch.notebook_id = %s
                  AND ch.embedding IS NOT NULL
                  AND vector_dims(ch.embedding) = %s
                  AND EXISTS (
                      SELECT 1 FROM llm_notebook_sources s
                      WHERE s.id = ch.source_id AND s.enabled = TRUE
                  )
                ORDER BY ch.embedding <=> %s::vector ASC, ch.source_id ASC, ch.chunk_index ASC
                LIMIT %s
                """,
                (vec_lit, notebook_id, dims, vec_lit, max(1, limit)),
            )
            rows = await cur.fetchall()
        return [
            (_row_to_notebook_chunk(row[:12]), float(row[12] or 0.0)) for row in rows
        ]

    async def add_notebook_note(
        self,
        notebook_id: int,
        payload: NotebookNoteCreateRequest,
    ) -> NotebookNoteRecord:
        """Create and persist a Note or Studio briefing inside a Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM llm_notebooks WHERE id = %s", (notebook_id,)
                )
                if await cur.fetchone() is None:
                    raise NotebookNotFoundError(f"Unknown notebook: {notebook_id}")
                await cur.execute(
                    f"""
                    INSERT INTO llm_notebook_notes (notebook_id, title, content, note_type)
                    VALUES (%s, %s, %s, %s)
                    RETURNING {_NOTEBOOK_NOTE_COLUMNS}
                    """,
                    (notebook_id, payload.title, payload.content, payload.note_type),
                )
                row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return _row_to_notebook_note(row)

    async def list_notebook_notes(self, notebook_id: int) -> list[NotebookNoteRecord]:
        """List saved Notes and Briefings inside a Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_NOTEBOOK_NOTE_COLUMNS}
                FROM llm_notebook_notes
                WHERE notebook_id = %s
                ORDER BY id DESC
                """,
                (notebook_id,),
            )
            rows = await cur.fetchall()
        return [_row_to_notebook_note(row) for row in rows]

    async def get_notebook_note(
        self,
        notebook_id: int,
        note_id: int,
    ) -> NotebookNoteRecord | None:
        """Fetch a single Note from a Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_NOTEBOOK_NOTE_COLUMNS}
                FROM llm_notebook_notes
                WHERE notebook_id = %s AND id = %s
                """,
                (notebook_id, note_id),
            )
            row = await cur.fetchone()
        return _row_to_notebook_note(row) if row is not None else None

    async def update_notebook_note(
        self,
        notebook_id: int,
        note_id: int,
        *,
        title: str | None = None,
        content: str | None = None,
    ) -> NotebookNoteRecord | None:
        """Update a Note's title and/or content inside a Notebook."""
        existing = await self.get_notebook_note(notebook_id, note_id)
        if existing is None:
            return None
        new_title = title.strip()[:120] if title is not None else existing.title
        new_content = content.strip() if content is not None else existing.content
        if not new_title or not new_content:
            raise ValueError("Note title and content cannot be empty")
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    UPDATE llm_notebook_notes
                    SET title = %s, content = %s
                    WHERE notebook_id = %s AND id = %s
                    RETURNING {_NOTEBOOK_NOTE_COLUMNS}
                    """,
                    (new_title, new_content, notebook_id, note_id),
                )
                row = await cur.fetchone()
                await cur.execute(
                    "UPDATE llm_notebooks SET updated_at = NOW() WHERE id = %s",
                    (notebook_id,),
                )
            await conn.commit()
        return _row_to_notebook_note(row) if row is not None else None

    async def delete_notebook_note(self, notebook_id: int, note_id: int) -> bool:
        """Delete a Note from a Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM llm_notebook_notes WHERE notebook_id = %s AND id = %s",
                    (notebook_id, note_id),
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

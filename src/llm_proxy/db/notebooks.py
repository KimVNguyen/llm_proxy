"""PostgreSQL repository methods for Notebooks, Sources, Chunks, and Notes."""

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
    NotebookChunkRecord,
    NotebookNoteCreateRequest,
    NotebookNoteRecord,
    NotebookNotFoundError,
    NotebookRecord,
    NotebookSourceCreateRequest,
    NotebookSourceRecord,
    NotebookUpsertRequest,
)


def _format_pgvector(vec: list[float]) -> str:
    return "[" + ",".join(f"{float(v):.8g}" for v in vec) + "]"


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
                       (SELECT COUNT(*) FROM llm_notebook_sources s WHERE s.notebook_id = n.id),
                       (SELECT COUNT(*) FROM llm_notebook_notes nt WHERE nt.notebook_id = n.id),
                       n.created_at, n.updated_at
                FROM llm_notebooks n
                ORDER BY n.updated_at DESC, n.id DESC
                """
            )
            rows = await cur.fetchall()
        return [_row_to_notebook(row) for row in rows]

    async def delete_notebook(self, notebook_id: int) -> bool:
        """Delete a Notebook and cascade-delete its sources, chunks, and notes."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM llm_notebooks WHERE id = %s", (notebook_id,))
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def add_notebook_source(
        self,
        notebook_id: int,
        payload: NotebookSourceCreateRequest,
    ) -> NotebookSourceRecord:
        """Add a source document to a Notebook and index its RAG chunks."""
        from llm_proxy.notebooks_rag import chunk_document_text

        pool = self._require_pool()
        chunks = chunk_document_text(payload.title, payload.content)
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1 FROM llm_notebooks WHERE id = %s", (notebook_id,))
                if await cur.fetchone() is None:
                    raise NotebookNotFoundError(f"Unknown notebook: {notebook_id}")
                await cur.execute(
                    """
                    INSERT INTO llm_notebook_sources (notebook_id, title, source_type, content, enabled)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (notebook_id, payload.title, payload.source_type, payload.content, payload.enabled),
                )
                src_row = await cur.fetchone()
                assert src_row is not None
                source_id = int(src_row[0])
                for idx, (chunk_title, chunk_body) in enumerate(chunks):
                    await cur.execute(
                        """
                        INSERT INTO llm_notebook_chunks (notebook_id, source_id, chunk_index, title, content)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (notebook_id, source_id, idx, chunk_title, chunk_body),
                    )
                await cur.execute(
                    "UPDATE llm_notebooks SET updated_at = NOW() WHERE id = %s",
                    (notebook_id,),
                )
            await conn.commit()

        sources = await self.list_notebook_sources(notebook_id)
        for src in sources:
            if src.id == source_id:
                return src
        raise RuntimeError("Failed to reload created notebook source")

    async def list_notebook_sources(self, notebook_id: int) -> list[NotebookSourceRecord]:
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
        for src in await self.list_notebook_sources(notebook_id):
            if src.id == source_id:
                return src
        return None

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

    async def set_notebook_chunk_embedding(self, chunk_id: int, embedding: list[float]) -> None:
        """Persist an embedding vector for a Notebook chunk."""
        pool = self._require_pool()
        vec_lit = _format_pgvector(embedding)
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE llm_notebook_chunks SET embedding = %s::vector WHERE id = %s",
                    (vec_lit, chunk_id),
                )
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
                       ts_rank_cd(search_tsv, websearch_to_tsquery('english', %s)) AS rank
                FROM llm_notebook_chunks ch
                WHERE ch.notebook_id = %s
                  AND EXISTS (
                      SELECT 1 FROM llm_notebook_sources s
                      WHERE s.id = ch.source_id AND s.enabled = TRUE
                  )
                  AND ch.search_tsv @@ websearch_to_tsquery('english', %s)
                ORDER BY rank DESC, ch.source_id ASC, ch.chunk_index ASC
                LIMIT %s
                """,
                (bounded_query, notebook_id, bounded_query, max(1, limit)),
            )
            rows = await cur.fetchall()
        return [(_row_to_notebook_chunk(row[:7]), float(row[7] or 0.0)) for row in rows]

    async def add_notebook_note(
        self,
        notebook_id: int,
        payload: NotebookNoteCreateRequest,
    ) -> NotebookNoteRecord:
        """Create and persist a Note or Studio briefing inside a Notebook."""
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1 FROM llm_notebooks WHERE id = %s", (notebook_id,))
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

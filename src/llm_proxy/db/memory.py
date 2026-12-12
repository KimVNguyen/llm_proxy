"""PostgreSQL repository methods for persistent Memory Collections and RAG entries."""

from typing import Any

from psycopg.types.json import Jsonb

from llm_proxy.db.schema import (
    _MEMORY_ENTRY_COLUMNS,
    _row_to_memory_collection,
    _row_to_memory_entry,
    normalize_node_name,
)
from llm_proxy.models import (
    MemoryCollectionNotFoundError,
    MemoryCollectionRecord,
    MemoryCollectionUpsertRequest,
    MemoryEntryRecord,
    MemoryEntryUpsertRequest,
)


def _format_pgvector(vec: list[float]) -> str:
    return "[" + ",".join(f"{float(v):.8g}" for v in vec) + "]"


class MemoryRepositoryMixin:
    """Async repository methods for llm_memory_collections and llm_memory_entries."""

    def _require_pool(self) -> Any:
        raise NotImplementedError

    async def upsert_memory_collection(
        self,
        collection_name: str,
        payload: MemoryCollectionUpsertRequest,
    ) -> MemoryCollectionRecord:
        """Create or update a persistent memory collection."""
        normalized = normalize_node_name(collection_name)
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO llm_memory_collections (
                        collection_name, title, description, enabled, updated_at
                    )
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (collection_name) DO UPDATE SET
                        title = EXCLUDED.title,
                        description = EXCLUDED.description,
                        enabled = EXCLUDED.enabled,
                        updated_at = NOW()
                    """,
                    (normalized, payload.title, payload.description.strip(), payload.enabled),
                )
            await conn.commit()
        record = await self.get_memory_collection(normalized)
        assert record is not None
        return record

    async def get_memory_collection(
        self,
        collection_name: str,
    ) -> MemoryCollectionRecord | None:
        """Fetch a single memory collection with its entry count."""
        normalized = normalize_node_name(collection_name)
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT c.collection_name, c.title, c.description, c.enabled,
                       COUNT(e.id) AS entry_count, c.updated_at
                FROM llm_memory_collections c
                LEFT JOIN llm_memory_entries e ON e.collection_name = c.collection_name
                WHERE c.collection_name = %s
                GROUP BY c.collection_name
                """,
                (normalized,),
            )
            row = await cur.fetchone()
        return _row_to_memory_collection(row) if row else None

    async def list_memory_collections(self) -> list[MemoryCollectionRecord]:
        """List all memory collections ordered by name."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT c.collection_name, c.title, c.description, c.enabled,
                       COUNT(e.id) AS entry_count, c.updated_at
                FROM llm_memory_collections c
                LEFT JOIN llm_memory_entries e ON e.collection_name = c.collection_name
                GROUP BY c.collection_name
                ORDER BY c.collection_name ASC
                """
            )
            rows = await cur.fetchall()
        return [_row_to_memory_collection(row) for row in rows]

    async def delete_memory_collection(self, collection_name: str) -> bool:
        """Delete a memory collection and cascade-delete its entries."""
        normalized = normalize_node_name(collection_name)
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM llm_memory_collections WHERE collection_name = %s",
                    (normalized,),
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def upsert_memory_entry(
        self,
        collection_name: str,
        payload: MemoryEntryUpsertRequest,
        *,
        entry_id: int | None = None,
    ) -> MemoryEntryRecord:
        """Insert or update a memory entry inside an existing collection."""
        normalized = normalize_node_name(collection_name)
        pool = self._require_pool()
        clean_keywords = [k.strip().lower() for k in payload.keywords if k.strip()]

        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM llm_memory_collections WHERE collection_name = %s",
                    (normalized,),
                )
                if await cur.fetchone() is None:
                    raise MemoryCollectionNotFoundError(f"Unknown memory collection: {normalized}")

                if entry_id is not None:
                    await cur.execute(
                        f"""
                        UPDATE llm_memory_entries
                        SET title = %s,
                            content = %s,
                            keywords = %s,
                            always_include = %s,
                            priority = %s,
                            updated_at = NOW()
                        WHERE id = %s AND collection_name = %s
                        RETURNING {_MEMORY_ENTRY_COLUMNS}
                        """,
                        (
                            payload.title,
                            payload.content,
                            Jsonb(clean_keywords),
                            payload.always_include,
                            payload.priority,
                            entry_id,
                            normalized,
                        ),
                    )
                else:
                    await cur.execute(
                        f"""
                        INSERT INTO llm_memory_entries (
                            collection_name, title, content, keywords, always_include, priority
                        )
                        VALUES (%s, %s, %s, %s, %s, %s)
                        RETURNING {_MEMORY_ENTRY_COLUMNS}
                        """,
                        (
                            normalized,
                            payload.title,
                            payload.content,
                            Jsonb(clean_keywords),
                            payload.always_include,
                            payload.priority,
                        ),
                    )
                row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise MemoryCollectionNotFoundError(f"Unknown memory entry {entry_id} in {normalized}")
        return _row_to_memory_entry(row)

    async def list_memory_entries(
        self,
        collection_name: str,
    ) -> list[MemoryEntryRecord]:
        """List all memory entries belonging to a collection."""
        normalized = normalize_node_name(collection_name)
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_MEMORY_ENTRY_COLUMNS}
                FROM llm_memory_entries
                WHERE collection_name = %s
                ORDER BY always_include DESC, priority DESC, id ASC
                """,
                (normalized,),
            )
            rows = await cur.fetchall()
        return [_row_to_memory_entry(row) for row in rows]

    async def delete_memory_entry(self, collection_name: str, entry_id: int) -> bool:
        """Delete a single memory entry by ID within a collection."""
        normalized = normalize_node_name(collection_name)
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM llm_memory_entries WHERE collection_name = %s AND id = %s",
                    (normalized, entry_id),
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def set_memory_entry_embedding(
        self,
        entry_id: int,
        embedding: list[float],
    ) -> None:
        """Persist an embedding vector for a memory entry."""
        pool = self._require_pool()
        vec_lit = _format_pgvector(embedding)
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE llm_memory_entries SET embedding = %s::vector WHERE id = %s",
                    (vec_lit, entry_id),
                )
            await conn.commit()

    async def search_memory_entries_lexical(
        self,
        collection_names: list[str],
        query: str,
        *,
        limit: int = 20,
    ) -> list[tuple[MemoryEntryRecord, float]]:
        """Rank entries in selected enabled collections using PostgreSQL tsvector ts_rank_cd."""
        if not collection_names or not query.strip():
            return []
        bounded_query = query.strip()[:1000]
        normalized = [normalize_node_name(n) for n in collection_names]
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_MEMORY_ENTRY_COLUMNS},
                       ts_rank_cd(e.search_tsv, websearch_to_tsquery('english', %s)) AS rank
                FROM llm_memory_entries e
                WHERE EXISTS (
                    SELECT 1 FROM llm_memory_collections c
                    WHERE c.collection_name = e.collection_name AND c.enabled = TRUE
                )
                  AND e.collection_name = ANY(%s)
                  AND e.search_tsv @@ websearch_to_tsquery('english', %s)
                ORDER BY rank DESC, e.priority DESC, e.id ASC
                LIMIT %s
                """,
                (bounded_query, normalized, bounded_query, max(1, limit)),
            )
            rows = await cur.fetchall()
        return [(_row_to_memory_entry(row[:9]), float(row[9] or 0.0)) for row in rows]

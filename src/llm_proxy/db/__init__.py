"""Database package exporting Database, NodeSelector, schema, and helpers."""

from typing import Any

import psycopg
from psycopg_pool import AsyncConnectionPool

from llm_proxy.crypto import SecretBox
from llm_proxy.db.chat import ChatRepositoryMixin
from llm_proxy.db.mcp import McpRepositoryMixin
from llm_proxy.db.nodes import NodesRepositoryMixin
from llm_proxy.db.notebooks import NotebooksRepositoryMixin
from llm_proxy.db.requests import RequestsRepositoryMixin
from llm_proxy.db.schema import SCHEMA_SQL, normalize_node_name
from llm_proxy.db.selector import NodeSelector, select_instance_for_model
from llm_proxy.db.workspaces import WorkspacesRepositoryMixin


class Database(
    NodesRepositoryMixin,
    RequestsRepositoryMixin,
    ChatRepositoryMixin,
    McpRepositoryMixin,
    NotebooksRepositoryMixin,
    WorkspacesRepositoryMixin,
):
    """Async PostgreSQL repository backed by psycopg AsyncConnectionPool."""

    def __init__(
        self,
        database_url: str | None = None,
        *,
        pool: Any = None,
        secret_box: SecretBox | None = None,
    ) -> None:
        """Initialize repository; production callers must pass `secret_box=create_secret_box(settings)` so encrypted keys persist across restarts."""
        self.database_url = database_url
        self.pool = pool
        self.secret_box = secret_box if secret_box is not None else SecretBox("")

    def _require_pool(self) -> Any:
        if self.pool is None:
            raise RuntimeError("Database connection pool is not initialized")
        return self.pool

    async def open(self) -> None:
        """Open the underlying connection pool."""
        if self.pool is None:
            if not self.database_url:
                raise RuntimeError("database_url is required to open Database pool")
            self.pool = AsyncConnectionPool(
                conninfo=self.database_url,
                min_size=2,
                max_size=20,
                open=False,
            )
        await self.pool.open()

    async def close(self) -> None:
        """Close the underlying connection pool."""
        if self.pool is not None:
            await self.pool.close()

    async def check_health(self) -> bool:
        """Verify database connectivity."""
        try:
            async with self._require_pool().connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT 1")
                row = await cur.fetchone()
                return bool(row and row[0] == 1)
        except (psycopg.Error, RuntimeError, OSError):
            return False

    async def run_migrations(self) -> None:
        """Apply idempotent DDL migrations for llm_proxy tables."""
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(SCHEMA_SQL)
            await conn.commit()


__all__ = [
    "SCHEMA_SQL",
    "Database",
    "NodeSelector",
    "normalize_node_name",
    "select_instance_for_model",
]

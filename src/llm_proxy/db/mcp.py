"""PostgreSQL repository methods for configured MCP tool servers."""

import logging
from typing import Any

from psycopg.types.json import Jsonb

from llm_proxy.crypto import SecretBox
from llm_proxy.db.schema import (
    _MCP_SERVER_COLUMNS,
    _row_to_mcp_server,
    normalize_node_name,
)
from llm_proxy.models import (
    McpServerNotFoundError,
    McpServerRecord,
    McpServerUpsertRequest,
    SecretDecryptionError,
)

logger = logging.getLogger(__name__)


class McpRepositoryMixin:
    """Async repository methods for llm_mcp_servers."""

    secret_box: SecretBox

    def _require_pool(self) -> Any:
        raise NotImplementedError

    async def upsert_mcp_server(
        self,
        server_name: str,
        payload: McpServerUpsertRequest,
    ) -> McpServerRecord:
        """Create or update an MCP server configuration and optionally its encrypted API key."""
        normalized_name = normalize_node_name(server_name)
        pool = self._require_pool()
        keep_existing_key = payload.api_key is None
        encrypted_api_key = ""
        if payload.api_key is not None and payload.api_key.strip():
            encrypted_api_key = self.secret_box.encrypt(payload.api_key.strip())

        base_url = payload.base_url.strip().rstrip("/") if payload.base_url else ""
        command = payload.command.strip() if payload.command else ""
        args = [str(a) for a in payload.args]
        env_keys = [str(k).strip() for k in payload.env_keys if str(k).strip()]
        allowed_tools = [
            str(t).strip() for t in payload.allowed_tools if str(t).strip()
        ]

        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    INSERT INTO llm_mcp_servers (
                        server_name, transport, base_url, command, args, env_keys,
                        enabled, allowed_tools, api_key_encrypted, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (server_name) DO UPDATE SET
                        transport = EXCLUDED.transport,
                        base_url = EXCLUDED.base_url,
                        command = EXCLUDED.command,
                        args = EXCLUDED.args,
                        env_keys = EXCLUDED.env_keys,
                        enabled = EXCLUDED.enabled,
                        allowed_tools = EXCLUDED.allowed_tools,
                        api_key_encrypted = CASE
                            WHEN %s THEN llm_mcp_servers.api_key_encrypted
                            ELSE EXCLUDED.api_key_encrypted
                        END,
                        updated_at = NOW()
                    RETURNING {_MCP_SERVER_COLUMNS}
                    """,
                    (
                        normalized_name,
                        payload.transport,
                        base_url,
                        command,
                        Jsonb(args),
                        Jsonb(env_keys),
                        payload.enabled,
                        Jsonb(allowed_tools),
                        encrypted_api_key,
                        keep_existing_key,
                    ),
                )
                row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return _row_to_mcp_server(row)

    async def get_mcp_server(self, server_name: str) -> McpServerRecord | None:
        """Fetch a single MCP server record by slug name."""
        normalized_name = normalize_node_name(server_name)
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_MCP_SERVER_COLUMNS} FROM llm_mcp_servers WHERE server_name = %s",
                (normalized_name,),
            )
            row = await cur.fetchone()
        return _row_to_mcp_server(row) if row else None

    async def list_mcp_servers(self) -> list[McpServerRecord]:
        """List all configured MCP servers ordered by name."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_MCP_SERVER_COLUMNS} FROM llm_mcp_servers ORDER BY server_name ASC"
            )
            rows = await cur.fetchall()
        return [_row_to_mcp_server(row) for row in rows]

    async def delete_mcp_server(self, server_name: str) -> bool:
        """Delete an MCP server record by name, returning True if a row was removed."""
        normalized_name = normalize_node_name(server_name)
        pool = self._require_pool()
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM llm_mcp_servers WHERE server_name = %s",
                    (normalized_name,),
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def get_mcp_server_api_key(self, server_name: str) -> str:
        """Decrypt and return the stored Bearer/API key for an MCP server (empty if unset)."""
        normalized_name = normalize_node_name(server_name)
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT api_key_encrypted FROM llm_mcp_servers WHERE server_name = %s",
                (normalized_name,),
            )
            row = await cur.fetchone()
        if not row or not row[0]:
            return ""
        try:
            return self.secret_box.decrypt(str(row[0]))
        except SecretDecryptionError:
            logger.error(
                "Failed to decrypt stored API key for MCP server %s",
                normalized_name,
            )
            return ""

    async def set_mcp_server_tools(
        self,
        server_name: str,
        tools: list[dict[str, Any]],
    ) -> McpServerRecord:
        """Update cached_tools and last_synced_at for an existing MCP server."""
        normalized_name = normalize_node_name(server_name)
        pool = self._require_pool()
        clean_tools = [t for t in tools if isinstance(t, dict) and t.get("name")]
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    UPDATE llm_mcp_servers
                    SET cached_tools = %s,
                        last_synced_at = NOW(),
                        updated_at = NOW()
                    WHERE server_name = %s
                    RETURNING {_MCP_SERVER_COLUMNS}
                    """,
                    (Jsonb(clean_tools), normalized_name),
                )
                row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise McpServerNotFoundError(f"Unknown MCP server: {normalized_name}")
        return _row_to_mcp_server(row)

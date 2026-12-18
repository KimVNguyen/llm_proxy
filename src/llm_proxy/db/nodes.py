"""PostgreSQL repository methods for GPU nodes, instances, and activity leases."""

import logging
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from llm_proxy.crypto import SecretBox
from llm_proxy.db.schema import (
    _INSTANCE_COLUMNS,
    _NODE_COLUMNS,
    _row_to_instance,
    _row_to_lease,
    _row_to_node,
    normalize_node_name,
)
from llm_proxy.models import (
    InstanceRecord,
    InstanceUpsertRequest,
    NodeLease,
    NodeNotFoundError,
    NodeRecord,
    NodeUpsertRequest,
    SecretDecryptionError,
    normalize_instance_model_catalog,
    sanitize_model_name,
)

logger = logging.getLogger(__name__)


class NodesRepositoryMixin:
    """Async repository methods for llm_nodes, llm_instances, and llm_node_leases."""

    secret_box: SecretBox

    def _require_pool(self) -> Any:
        raise NotImplementedError

    async def upsert_node(
        self,
        node_name: str,
        payload: NodeUpsertRequest,
        mac_address: str,
    ) -> NodeRecord:
        """Insert or update a managed GPU node record."""
        normalized = normalize_node_name(node_name)
        normalized_mac = mac_address.strip().lower()
        sql = f"""
        INSERT INTO llm_nodes (
            node_name, host, mac_address, broadcast_ip, wol_port,
            llm_base_url, health_path, max_active, max_queued, idle_seconds,
            last_activity_at, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
        ON CONFLICT (node_name) DO UPDATE SET
            host = EXCLUDED.host,
            mac_address = EXCLUDED.mac_address,
            broadcast_ip = EXCLUDED.broadcast_ip,
            wol_port = EXCLUDED.wol_port,
            llm_base_url = EXCLUDED.llm_base_url,
            health_path = EXCLUDED.health_path,
            max_active = EXCLUDED.max_active,
            max_queued = EXCLUDED.max_queued,
            idle_seconds = EXCLUDED.idle_seconds,
            updated_at = NOW()
        RETURNING {_NODE_COLUMNS}
        """
        params = (
            normalized,
            payload.host.strip(),
            normalized_mac,
            payload.broadcast_ip.strip(),
            payload.wol_port,
            payload.llm_base_url.rstrip("/"),
            payload.health_path,
            payload.max_active,
            payload.max_queued,
            payload.idle_seconds,
        )
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise RuntimeError("Failed to upsert node")
        return _row_to_node(row)

    async def get_node(self, node_name: str) -> NodeRecord | None:
        """Fetch a single node by normalized name."""
        normalized = normalize_node_name(node_name)
        sql = f"SELECT {_NODE_COLUMNS} FROM llm_nodes WHERE node_name = %s"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (normalized,))
            row = await cur.fetchone()
        return _row_to_node(row) if row is not None else None

    async def list_nodes(self) -> list[NodeRecord]:
        """List all managed GPU nodes ordered by name."""
        sql = f"SELECT {_NODE_COLUMNS} FROM llm_nodes ORDER BY node_name ASC"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql)
            rows = await cur.fetchall()
        return [_row_to_node(row) for row in rows]

    async def delete_node(self, node_name: str) -> bool:
        """Delete a node by name; returns True if a row was removed."""
        normalized = normalize_node_name(node_name)
        sql = "DELETE FROM llm_nodes WHERE node_name = %s RETURNING 1"
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (normalized,))
                row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def upsert_instance(
        self,
        instance_name: str,
        payload: InstanceUpsertRequest,
    ) -> InstanceRecord:
        """Insert or update an LLM instance associated with a managed node."""
        normalized_instance = normalize_node_name(instance_name)
        normalized_node = normalize_node_name(payload.node_name)
        node = await self.get_node(normalized_node)
        if node is None:
            raise NodeNotFoundError(f"Unknown node: {normalized_node}")
        keep_existing = payload.api_key is None
        encrypted_key = (
            self.secret_box.encrypt(payload.api_key) if payload.api_key else ""
        )
        sql = f"""
        INSERT INTO llm_instances (
            instance_name, node_name, model_name, llm_base_url,
            health_path, max_active, max_queued, enabled, api_key_encrypted, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
        ON CONFLICT (instance_name) DO UPDATE SET
            node_name = EXCLUDED.node_name,
            model_name = EXCLUDED.model_name,
            llm_base_url = EXCLUDED.llm_base_url,
            health_path = EXCLUDED.health_path,
            max_active = EXCLUDED.max_active,
            max_queued = EXCLUDED.max_queued,
            enabled = EXCLUDED.enabled,
            api_key_encrypted = CASE
                WHEN %s THEN llm_instances.api_key_encrypted
                ELSE EXCLUDED.api_key_encrypted
            END,
            updated_at = NOW()
        RETURNING {_INSTANCE_COLUMNS}
        """
        params = (
            normalized_instance,
            normalized_node,
            sanitize_model_name(payload.model_name),
            payload.llm_base_url.strip().rstrip("/"),
            payload.health_path.strip() or "/health",
            payload.max_active,
            payload.max_queued,
            payload.enabled,
            encrypted_key,
            keep_existing,
        )
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise RuntimeError("Failed to upsert instance")
        return _row_to_instance(row)

    async def get_instance(self, instance_name: str) -> InstanceRecord | None:
        """Fetch a single LLM instance by normalized name."""
        normalized = normalize_node_name(instance_name)
        sql = f"SELECT {_INSTANCE_COLUMNS} FROM llm_instances WHERE instance_name = %s"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (normalized,))
            row = await cur.fetchone()
        return _row_to_instance(row) if row is not None else None

    async def list_instances(
        self, node_name: str | None = None
    ) -> list[InstanceRecord]:
        """List LLM instances, optionally filtered by node_name."""
        if node_name is not None:
            normalized = normalize_node_name(node_name)
            sql = (
                f"SELECT {_INSTANCE_COLUMNS} FROM llm_instances "
                "WHERE node_name = %s ORDER BY instance_name ASC"
            )
            params: tuple[Any, ...] = (normalized,)
        else:
            sql = f"SELECT {_INSTANCE_COLUMNS} FROM llm_instances ORDER BY instance_name ASC"
            params = ()
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
        return [_row_to_instance(row) for row in rows]

    async def delete_instance(self, instance_name: str) -> bool:
        """Delete an LLM instance by normalized name."""
        normalized = normalize_node_name(instance_name)
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM llm_instances WHERE instance_name = %s",
                    (normalized,),
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted

    async def set_instance_models(
        self,
        instance_name: str,
        models: list[str],
        model_context_lengths: dict[str, int] | None = None,
        model_upstream_ids: dict[str, str] | None = None,
        model_modalities: dict[str, list[str]] | None = None,
    ) -> None:
        """Persist sanitized model IDs, context lengths, upstream ID map, and modalities."""
        normalized = normalize_node_name(instance_name)
        cleaned, ctx_clean, upstream_clean = normalize_instance_model_catalog(
            models,
            model_context_lengths,
            model_upstream_ids,
        )
        modalities_clean: dict[str, list[str]] = {}
        for raw_k, raw_v in (model_modalities or {}).items():
            clean_k = sanitize_model_name(str(raw_k))
            if clean_k and isinstance(raw_v, list):
                modalities_clean[clean_k] = [
                    str(m).strip().lower() for m in raw_v if str(m).strip()
                ]
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE llm_instances SET models = %s, model_context_lengths = %s, "
                    "model_upstream_ids = %s, model_modalities = %s, updated_at = NOW() "
                    "WHERE instance_name = %s",
                    (
                        Jsonb(cleaned),
                        Jsonb(ctx_clean),
                        Jsonb(upstream_clean),
                        Jsonb(modalities_clean),
                        normalized,
                    ),
                )
            await conn.commit()

    async def get_instance_upstream_model_id(
        self,
        instance_name: str,
        model_name: str,
    ) -> str:
        """Resolve the raw upstream model identifier for a sanitized model name."""
        clean = sanitize_model_name(model_name)
        normalized = normalize_node_name(instance_name)
        sql = "SELECT model_upstream_ids FROM llm_instances WHERE instance_name = %s"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (normalized,))
            row = await cur.fetchone()
        if row is not None and isinstance(row[0], dict):
            mapped = row[0].get(clean)
            if isinstance(mapped, str) and mapped.strip():
                return mapped.strip()
        return clean or model_name

    async def sanitize_stored_instance_models(self) -> int:
        """Sanitize any legacy filesystem model paths stored in Postgres."""
        updated = 0
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT instance_name, model_name, models, model_context_lengths, "
                    "model_upstream_ids FROM llm_instances"
                )
                for row in await cur.fetchall():
                    inst_name = str(row[0])
                    raw_model_name = str(row[1] or "")
                    clean_model_name = sanitize_model_name(raw_model_name)
                    raw_models = row[2] if isinstance(row[2], list) else []
                    raw_ctx = row[3] if isinstance(row[3], dict) else {}
                    raw_upstream = row[4] if isinstance(row[4], dict) else {}

                    extra_upstream = {str(k): str(v) for k, v in raw_upstream.items()}
                    if (
                        raw_model_name.strip()
                        and clean_model_name
                        and raw_model_name.strip() != clean_model_name
                        and clean_model_name not in extra_upstream
                    ):
                        extra_upstream[clean_model_name] = raw_model_name.strip()

                    clean_models, clean_ctx, upstream_map = (
                        normalize_instance_model_catalog(
                            [str(m) for m in raw_models],
                            raw_ctx,
                            extra_upstream,
                        )
                    )

                    if (
                        clean_model_name != raw_model_name
                        or clean_models != [str(x) for x in raw_models]
                        or clean_ctx != raw_ctx
                        or upstream_map != raw_upstream
                    ):
                        await cur.execute(
                            "UPDATE llm_instances SET model_name = %s, models = %s, "
                            "model_context_lengths = %s, model_upstream_ids = %s, "
                            "updated_at = NOW() WHERE instance_name = %s",
                            (
                                clean_model_name,
                                Jsonb(clean_models),
                                Jsonb(clean_ctx),
                                Jsonb(upstream_map),
                                inst_name,
                            ),
                        )
                        updated += 1

                for table_name in ("llm_chat_conversations", "llm_chat_messages"):
                    await cur.execute(
                        f"SELECT id, model FROM {table_name} WHERE model <> ''"
                    )
                    for row_id, raw_m in await cur.fetchall():
                        clean_m = sanitize_model_name(str(raw_m))
                        if clean_m != str(raw_m):
                            await cur.execute(
                                f"UPDATE {table_name} SET model = %s WHERE id = %s",
                                (clean_m, row_id),
                            )

                await cur.execute(
                    """
                    SELECT id, model, request_json, response_json
                    FROM llm_requests
                    WHERE model LIKE '%/%'
                       OR model LIKE '%\\\\%'
                       OR request_json->>'model' LIKE '%/%'
                       OR request_json->>'model' LIKE '%\\\\%'
                       OR response_json->>'model' LIKE '%/%'
                       OR response_json->>'model' LIKE '%\\\\%'
                    """
                )
                for req_id, req_model, req_json, resp_json in await cur.fetchall():
                    raw_m = str(req_model or "")
                    clean_m = sanitize_model_name(raw_m)
                    changed = clean_m != raw_m

                    new_req_json = req_json
                    if isinstance(req_json, dict) and isinstance(
                        req_json.get("model"), str
                    ):
                        clean_rj_m = sanitize_model_name(req_json["model"])
                        if clean_rj_m != req_json["model"]:
                            new_req_json = {**req_json, "model": clean_rj_m}
                            changed = True

                    new_resp_json = resp_json
                    if isinstance(resp_json, dict) and isinstance(
                        resp_json.get("model"), str
                    ):
                        clean_rp_m = sanitize_model_name(resp_json["model"])
                        if clean_rp_m != resp_json["model"]:
                            new_resp_json = {**resp_json, "model": clean_rp_m}
                            changed = True

                    if changed:
                        await cur.execute(
                            "UPDATE llm_requests SET model = %s, request_json = %s, "
                            "response_json = %s WHERE id = %s",
                            (
                                clean_m,
                                Jsonb(new_req_json)
                                if isinstance(new_req_json, dict)
                                else new_req_json,
                                Jsonb(new_resp_json)
                                if isinstance(new_resp_json, dict)
                                else new_resp_json,
                                req_id,
                            ),
                        )
            await conn.commit()
        return updated

    async def get_instance_api_key(self, instance_name: str) -> str:
        """Decrypt and return the stored upstream API key for an instance, or empty string."""
        normalized = normalize_node_name(instance_name)
        sql = "SELECT api_key_encrypted FROM llm_instances WHERE instance_name = %s"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (normalized,))
            row = await cur.fetchone()
        if row is None or not row[0]:
            return ""
        return self.secret_box.decrypt(str(row[0]))

    async def get_instance_dispatch_meta(
        self,
        instance_name: str,
        model_name: str = "",
    ) -> tuple[str, str]:
        """Fetch decrypted API key and upstream model ID mapping in a single DB query."""
        normalized = normalize_node_name(instance_name)
        clean = sanitize_model_name(model_name)
        sql = (
            "SELECT api_key_encrypted, model_upstream_ids "
            "FROM llm_instances WHERE instance_name = %s"
        )
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (normalized,))
            row = await cur.fetchone()
        if row is None:
            return "", clean or model_name
        api_key = self.secret_box.decrypt(str(row[0])) if row[0] else ""
        upstream_model = clean or model_name
        if clean and isinstance(row[1], dict):
            mapped = row[1].get(clean)
            if isinstance(mapped, str) and mapped.strip():
                upstream_model = mapped.strip()
        return api_key, upstream_model

    async def rotate_instance_api_keys(self) -> int:
        """Re-encrypt stored instance API keys under the primary HKDF key."""
        rotated = 0
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT instance_name, api_key_encrypted FROM llm_instances "
                    "WHERE api_key_encrypted <> ''"
                )
                rows = await cur.fetchall()
                for inst_name, raw_ct in rows:
                    ct = str(raw_ct or "")
                    if not ct:
                        continue
                    try:
                        new_ct = self.secret_box.rotate(ct)
                    except SecretDecryptionError:
                        logger.error(
                            "Unable to decrypt stored API key for instance %s during rotation",
                            inst_name,
                        )
                        continue
                    if new_ct != ct:
                        await cur.execute(
                            "UPDATE llm_instances SET api_key_encrypted = %s, "
                            "updated_at = NOW() WHERE instance_name = %s",
                            (new_ct, str(inst_name)),
                        )
                        rotated += 1
            await conn.commit()
        return rotated

    async def acquire_lease(
        self,
        node_name: str,
        owner: str,
        ttl_seconds: int,
        request_id: int | None = None,
    ) -> NodeLease:
        """Create a timed activity lease and bump node last_activity_at in a single CTE."""
        normalized = normalize_node_name(node_name)
        sql = """
        WITH inserted AS (
            INSERT INTO llm_node_leases (node_name, owner, request_id, expires_at)
            VALUES (%s, %s, %s, NOW() + make_interval(secs => %s))
            RETURNING lease_id, node_name, owner, request_id, expires_at
        ),
        touched AS (
            UPDATE llm_nodes
            SET last_activity_at = NOW()
            WHERE node_name = (SELECT node_name FROM inserted)
        )
        SELECT lease_id, node_name, owner, request_id, expires_at
        FROM inserted
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (normalized, owner, request_id, ttl_seconds))
                row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise RuntimeError("Failed to acquire lease")
        return _row_to_lease(row)

    async def renew_or_acquire_lease(
        self,
        node_name: str,
        owner: str,
        ttl_seconds: int,
        request_id: int | None = None,
    ) -> NodeLease:
        """Extend an active lease for (node_name, owner) or acquire a new lease atomically."""
        normalized = normalize_node_name(node_name)
        if owner == "ui-chat":
            upsert_sql = """
            INSERT INTO llm_node_leases (node_name, owner, request_id, expires_at)
            VALUES (%s, %s, %s, NOW() + make_interval(secs => %s))
            ON CONFLICT (node_name, owner) WHERE owner = 'ui-chat'
            DO UPDATE SET
                expires_at = NOW() + make_interval(secs => %s),
                request_id = COALESCE(EXCLUDED.request_id, llm_node_leases.request_id)
            RETURNING lease_id, node_name, owner, request_id, expires_at
            """
            async with self._require_pool().connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        upsert_sql,
                        (normalized, owner, request_id, ttl_seconds, ttl_seconds),
                    )
                    row = await cur.fetchone()
                await conn.commit()
            if row is None:
                raise RuntimeError("Failed to upsert ui-chat lease")
            return _row_to_lease(row)

        update_sql = """
        UPDATE llm_node_leases
        SET expires_at = NOW() + make_interval(secs => %s),
            request_id = COALESCE(%s, request_id)
        WHERE lease_id = (
            SELECT lease_id
            FROM llm_node_leases
            WHERE node_name = %s AND owner = %s AND expires_at > NOW()
            ORDER BY expires_at DESC
            LIMIT 1
        )
        RETURNING lease_id, node_name, owner, request_id, expires_at
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    update_sql, (ttl_seconds, request_id, normalized, owner)
                )
                row = await cur.fetchone()
            if row is not None:
                await conn.commit()
                return _row_to_lease(row)
        return await self.acquire_lease(
            normalized, owner, ttl_seconds, request_id=request_id
        )

    async def refresh_lease(self, lease_id: UUID, ttl_seconds: int) -> bool:
        """Extend an active lease expiration timestamp."""
        sql = """
        UPDATE llm_node_leases
        SET expires_at = NOW() + make_interval(secs => %s)
        WHERE lease_id = %s
        RETURNING lease_id
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (ttl_seconds, lease_id))
                row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def release_lease(self, lease_id: UUID) -> None:
        """Delete a lease and update the node's last_activity_at timestamp."""
        sql = """
        WITH deleted AS (
            DELETE FROM llm_node_leases
            WHERE lease_id = %s
            RETURNING node_name
        )
        UPDATE llm_nodes
        SET last_activity_at = NOW()
        FROM deleted
        WHERE llm_nodes.node_name = deleted.node_name
        RETURNING deleted.node_name
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (lease_id,))
            await conn.commit()

    async def prune_expired_leases(self) -> int:
        """Delete expired leases and return the number removed."""
        sql = """
        WITH pruned AS (
            DELETE FROM llm_node_leases
            WHERE expires_at <= NOW()
            RETURNING 1
        )
        SELECT COUNT(*) FROM pruned
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql)
                row = await cur.fetchone()
            await conn.commit()
        return int(row[0]) if row is not None else 0

    async def count_active_leases(self, node_name: str) -> int:
        """Count unexpired leases held against a node."""
        normalized = normalize_node_name(node_name)
        sql = """
        SELECT COUNT(*)
        FROM llm_node_leases
        WHERE node_name = %s AND expires_at > NOW()
        """
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (normalized,))
            row = await cur.fetchone()
        return int(row[0]) if row is not None else 0

    async def get_lease(self, lease_id: UUID) -> NodeLease | None:
        """Fetch an unexpired lease by ID."""
        sql = """
        SELECT lease_id, node_name, owner, request_id, expires_at
        FROM llm_node_leases
        WHERE lease_id = %s AND expires_at > NOW()
        """
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (lease_id,))
            row = await cur.fetchone()
        return _row_to_lease(row) if row is not None else None

    async def list_active_leases(self, node_name: str | None = None) -> list[NodeLease]:
        """List all unexpired leases, optionally filtered by node."""
        if node_name is not None:
            normalized = normalize_node_name(node_name)
            sql = """
            SELECT lease_id, node_name, owner, request_id, expires_at
            FROM llm_node_leases
            WHERE node_name = %s AND expires_at > NOW()
            ORDER BY expires_at ASC
            """
            params: tuple[Any, ...] = (normalized,)
        else:
            sql = """
            SELECT lease_id, node_name, owner, request_id, expires_at
            FROM llm_node_leases
            WHERE expires_at > NOW()
            ORDER BY expires_at ASC
            """
            params = ()
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
        return [_row_to_lease(row) for row in rows]

    async def touch_node_activity(self, node_name: str) -> None:
        """Update last_activity_at to NOW() for a node."""
        normalized = normalize_node_name(node_name)
        sql = "UPDATE llm_nodes SET last_activity_at = NOW() WHERE node_name = %s"
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (normalized,))
            await conn.commit()

    async def get_idle_candidates(self) -> list[NodeRecord]:
        """Return nodes with zero active leases whose idle_seconds window has elapsed."""
        cols = ", ".join(f"n.{c.strip()}" for c in _NODE_COLUMNS.split(","))
        sql = f"""
        SELECT {cols}
        FROM llm_nodes n
        WHERE NOT EXISTS (
            SELECT 1 FROM llm_node_leases l
            WHERE l.node_name = n.node_name AND l.expires_at > NOW()
        )
          AND EXTRACT(EPOCH FROM (NOW() - n.last_activity_at)) >= n.idle_seconds
        ORDER BY n.node_name ASC
        """
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql)
            rows = await cur.fetchall()
        return [_row_to_node(row) for row in rows]

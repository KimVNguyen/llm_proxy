"""PostgreSQL repository methods for request logging and node metrics."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from psycopg.types.json import Jsonb

from llm_proxy.db.schema import _REQUEST_COLUMNS, _row_to_request, normalize_node_name
from llm_proxy.models import (
    AuditLogEntry,
    RequestRecord,
    sanitize_error_text,
    sanitize_model_name,
)


class RequestsRepositoryMixin:
    """Async repository methods for llm_requests queries and telemetry."""

    def _require_pool(self) -> Any:
        raise NotImplementedError

    async def create_request(
        self,
        *,
        node_name: str,
        instance_name: str = "",
        path: str,
        model: str,
        stream: bool,
        status: str,
        request_json: dict[str, Any],
        job_id: int | None = None,
    ) -> RequestRecord:
        """Insert a new llm_requests row."""
        normalized = normalize_node_name(node_name)
        norm_inst = normalize_node_name(instance_name) if instance_name.strip() else ""
        sql = f"""
        INSERT INTO llm_requests (
            node_name, instance_name, path, model, stream, status, request_json, job_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING {_REQUEST_COLUMNS}
        """
        params = (
            normalized,
            norm_inst,
            path,
            sanitize_model_name(model),
            stream,
            status,
            Jsonb(request_json),
            job_id,
        )
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise RuntimeError("Failed to create request record")
        return _row_to_request(row)

    async def mark_request_running(self, request_id: int) -> None:
        """Transition a queued request to running."""
        sql = "UPDATE llm_requests SET status = 'running' WHERE id = %s"
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (request_id,))
            await conn.commit()

    async def claim_queued_request(self, request_id: int) -> bool:
        """Atomically transition a queued/waking request to running; return False if cancelled/terminal."""
        sql = """
        UPDATE llm_requests
        SET status = 'running'
        WHERE id = %s AND status IN ('queued', 'waking')
        RETURNING id
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (request_id,))
                row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def complete_request(
        self,
        request_id: int,
        *,
        status: str,
        response_json: dict[str, Any] | None = None,
        assembled_text: str | None = None,
        error: str | None = None,
    ) -> None:
        """Finalize an llm_requests row with response payload or error."""
        sql = """
        UPDATE llm_requests
        SET status = %s,
            response_json = %s,
            assembled_text = %s,
            error = %s,
            completed_at = NOW()
        WHERE id = %s
        """
        params = (
            status,
            Jsonb(response_json) if response_json is not None else None,
            assembled_text,
            sanitize_error_text(error) if error is not None else None,
            request_id,
        )
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
            await conn.commit()

    async def set_request_job_id(self, request_id: int, job_id: int) -> None:
        """Associate an llm_requests row with its Procrastinate job ID."""
        sql = "UPDATE llm_requests SET job_id = %s WHERE id = %s"
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (job_id, request_id))
            await conn.commit()

    async def get_request(self, request_id: int) -> RequestRecord | None:
        """Fetch an llm_requests row by primary key."""
        sql = f"SELECT {_REQUEST_COLUMNS} FROM llm_requests WHERE id = %s"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (request_id,))
            row = await cur.fetchone()
        return _row_to_request(row) if row is not None else None

    async def get_request_by_job_id(self, job_id: int) -> RequestRecord | None:
        """Fetch an llm_requests row by Procrastinate job_id."""
        sql = f"SELECT {_REQUEST_COLUMNS} FROM llm_requests WHERE job_id = %s"
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (job_id,))
            row = await cur.fetchone()
        return _row_to_request(row) if row is not None else None

    async def list_requests(
        self,
        *,
        node_name: str | None = None,
        status: str | None = None,
        batch_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RequestRecord]:
        """Query recent logged requests with optional filtering."""
        clauses: list[str] = []
        params: list[Any] = []
        if node_name is not None:
            clauses.append("node_name = %s")
            params.append(normalize_node_name(node_name))
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if batch_only:
            clauses.append("job_id IS NOT NULL")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
        SELECT {_REQUEST_COLUMNS}
        FROM llm_requests
        {where_sql}
        ORDER BY id DESC
        LIMIT %s OFFSET %s
        """
        params.extend([limit, offset])

        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()
        return [_row_to_request(row) for row in rows]

    async def get_node_metrics(self) -> dict[str, dict[str, Any]]:
        """Return per-node request counts and timestamps aggregated from llm_requests."""
        sql = """
        SELECT
            node_name,
            COUNT(*) AS total_requests,
            COUNT(*) FILTER (WHERE status IN ('queued', 'waking', 'running')) AS active_requests,
            COUNT(*) FILTER (WHERE status = 'failed') AS failed_requests,
            MAX(created_at) AS last_request_at
        FROM llm_requests
        WHERE node_name IS NOT NULL
        GROUP BY node_name
        """
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql)
            rows = await cur.fetchall()
        return {
            str(row[0]): {
                "total_requests": int(row[1]),
                "active_requests": int(row[2]),
                "failed_requests": int(row[3]),
                "last_request_at": row[4],
            }
            for row in rows
        }

    async def prune_old_requests(
        self,
        retention_days: int = 30,
        max_rows: int = 5000,
    ) -> int:
        """Delete terminal request logs older than retention_days or beyond max_rows."""
        days = max(1, int(retention_days))
        cap = max(1, int(max_rows))
        sql = """
        WITH pruned AS (
            DELETE FROM llm_requests
            WHERE status NOT IN ('queued', 'waking', 'running')
              AND (
                  created_at < NOW() - make_interval(days => %s)
                  OR id NOT IN (
                      SELECT id
                      FROM llm_requests
                      ORDER BY id DESC
                      LIMIT %s
                  )
              )
            RETURNING 1
        )
        SELECT COUNT(*) FROM pruned
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (days, cap))
                row = await cur.fetchone()
            await conn.commit()
        return int(row[0]) if row is not None else 0

    @asynccontextmanager
    async def hold_execution_slot(
        self,
        slot_key: str,
        max_active: int,
    ) -> AsyncIterator[None]:
        """Hold a PostgreSQL session advisory lock slot (0..max_active-1) across server/worker."""
        slots = max(1, int(max_active))
        async with self._require_pool().connection() as conn:
            await conn.set_autocommit(True)
            acquired_idx: int | None = None
            try:
                while acquired_idx is None:
                    async with conn.cursor() as cur:
                        for idx in range(slots):
                            await cur.execute(
                                "SELECT pg_try_advisory_lock(hashtext(%s), %s)",
                                (slot_key, idx),
                            )
                            row = await cur.fetchone()
                            if row is not None and row[0]:
                                acquired_idx = idx
                                break
                    if acquired_idx is None:
                        await asyncio.sleep(0.1)
                yield
            finally:
                if acquired_idx is not None:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            "SELECT pg_advisory_unlock(hashtext(%s), %s)",
                            (slot_key, acquired_idx),
                        )

    async def record_audit_event(
        self,
        *,
        actor: str,
        action: str,
        target: str = "",
        detail: str = "",
    ) -> AuditLogEntry:
        """Persist a security audit log entry."""
        sql = """
        INSERT INTO llm_audit_log (actor, action, target, detail)
        VALUES (%s, %s, %s, %s)
        RETURNING id, actor, action, target, detail, created_at
        """
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    sql,
                    (
                        actor[:120] or "anonymous",
                        action[:80],
                        target[:120],
                        sanitize_error_text(detail)[:500],
                    ),
                )
                row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise RuntimeError("Failed to record audit event")
        return AuditLogEntry(
            id=int(row[0]),
            actor=str(row[1]),
            action=str(row[2]),
            target=str(row[3]),
            detail=str(row[4]),
            created_at=row[5],
        )

    async def list_audit_events(self, *, limit: int = 100) -> list[AuditLogEntry]:
        """List recent security audit log entries."""
        cap = max(1, min(500, int(limit)))
        sql = """
        SELECT id, actor, action, target, detail, created_at
        FROM llm_audit_log
        ORDER BY id DESC
        LIMIT %s
        """
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (cap,))
            rows = await cur.fetchall()
        return [
            AuditLogEntry(
                id=int(row[0]),
                actor=str(row[1]),
                action=str(row[2]),
                target=str(row[3]),
                detail=str(row[4]),
                created_at=row[5],
            )
            for row in rows
        ]

"""PostgreSQL repository methods for request logging and node metrics."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from psycopg.types.json import Jsonb

from llm_proxy.db.schema import _REQUEST_COLUMNS, _row_to_request, normalize_node_name
from llm_proxy.models import (
    AuditLogEntry,
    QueueJobRecord,
    QueueSummary,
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

    async def _has_procrastinate_jobs_table(self, cur: Any) -> bool:
        """Return True when Procrastinate tables have been initialized in Postgres."""
        await cur.execute("SELECT to_regclass('public.procrastinate_jobs')")
        row = await cur.fetchone()
        return row is not None and row[0] is not None

    async def list_queue_summary(self) -> list[QueueSummary]:
        """Return per-queue job counts and active worker heartbeat summary."""
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            if not await self._has_procrastinate_jobs_table(cur):
                return []
            await cur.execute(
                """
                SELECT COUNT(*)::int, MAX(last_heartbeat)
                FROM procrastinate_workers
                """
            )
            worker_row = await cur.fetchone()
            active_workers = int(worker_row[0]) if worker_row and worker_row[0] else 0
            latest_hb = worker_row[1] if worker_row else None

            await cur.execute(
                """
                SELECT
                    queue_name,
                    COUNT(*) FILTER (WHERE status = 'todo')::int AS todo,
                    COUNT(*) FILTER (WHERE status = 'doing')::int AS doing,
                    COUNT(*) FILTER (WHERE status = 'succeeded')::int AS succeeded,
                    COUNT(*) FILTER (WHERE status IN ('failed', 'aborted'))::int AS failed,
                    COUNT(*) FILTER (WHERE status = 'cancelled')::int AS cancelled
                FROM procrastinate_jobs
                GROUP BY queue_name
                ORDER BY queue_name ASC
                """
            )
            rows = await cur.fetchall()
        return [
            QueueSummary(
                queue_name=str(row[0]),
                todo=int(row[1] or 0),
                doing=int(row[2] or 0),
                succeeded=int(row[3] or 0),
                failed=int(row[4] or 0),
                cancelled=int(row[5] or 0),
                active_workers=active_workers,
                latest_heartbeat=latest_hb,
            )
            for row in rows
        ]

    async def list_queue_jobs(
        self,
        *,
        queue_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[QueueJobRecord]:
        """List Procrastinate jobs with optional queue/status filter and target labels."""
        cap = max(1, min(100, int(limit)))
        off = max(0, int(offset))
        conditions: list[str] = []
        params: list[Any] = []
        if queue_name and queue_name.strip():
            conditions.append("j.queue_name = %s")
            params.append(queue_name.strip())
        if status and status.strip():
            conditions.append("j.status::text = %s")
            params.append(status.strip())
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"""
        SELECT
            j.id,
            j.queue_name,
            j.task_name,
            j.status::text,
            j.attempts,
            j.args,
            j.scheduled_at,
            j.abort_requested,
            ev.last_event_at,
            nb.title AS notebook_title,
            src.title AS source_title
        FROM procrastinate_jobs j
        LEFT JOIN LATERAL (
            SELECT MAX(at) AS last_event_at
            FROM procrastinate_events e
            WHERE e.job_id = j.id
        ) ev ON true
        LEFT JOIN llm_notebooks nb
            ON j.args ? 'notebook_id'
           AND (j.args->>'notebook_id') ~ '^[0-9]+$'
           AND nb.id = (j.args->>'notebook_id')::bigint
        LEFT JOIN llm_notebook_sources src
            ON j.args ? 'source_id'
           AND (j.args->>'source_id') ~ '^[0-9]+$'
           AND src.id = (j.args->>'source_id')::bigint
        {where_sql}
        ORDER BY
            CASE
                WHEN j.status = 'doing' THEN 0
                WHEN j.status = 'todo' THEN 1
                WHEN j.status IN ('failed', 'aborted') THEN 2
                ELSE 3
            END,
            j.id DESC
        LIMIT %s OFFSET %s
        """
        params.extend([cap, off])
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            if not await self._has_procrastinate_jobs_table(cur):
                return []
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()
        results: list[QueueJobRecord] = []
        for row in rows:
            args_val = row[5] if isinstance(row[5], dict) else {}
            nb_title = str(row[9] or "").strip()
            src_title = str(row[10] or "").strip()
            if nb_title and src_title:
                target_label = f"{nb_title} / {src_title}"
            elif src_title:
                target_label = src_title
            elif "request_id" in args_val:
                node = str(args_val.get("node_name", "") or "").strip()
                path = str(args_val.get("path", "") or "").strip()
                target_label = (
                    f"Request #{args_val['request_id']} ({node} {path})".strip()
                )
            else:
                target_label = ""
            results.append(
                QueueJobRecord(
                    id=int(row[0]),
                    queue_name=str(row[1]),
                    task_name=str(row[2]),
                    status=str(row[3]),
                    attempts=int(row[4] or 0),
                    args=args_val,
                    target_label=target_label,
                    scheduled_at=row[6],
                    abort_requested=bool(row[7]),
                    last_event_at=row[8],
                )
            )
        return results

    async def cancel_queue_job(self, job_id: int) -> str | None:
        """Cancel a queued job or request abort on a running job; return new state or None."""
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                if not await self._has_procrastinate_jobs_table(cur):
                    return None
                await cur.execute(
                    """
                    UPDATE procrastinate_jobs
                    SET status = 'cancelled'
                    WHERE id = %s AND status = 'todo'
                    RETURNING 'cancelled'
                    """,
                    (job_id,),
                )
                row = await cur.fetchone()
                if row is None:
                    await cur.execute(
                        """
                        UPDATE procrastinate_jobs
                        SET abort_requested = true
                        WHERE id = %s AND status = 'doing'
                        RETURNING 'aborting'
                        """,
                        (job_id,),
                    )
                    row = await cur.fetchone()
            await conn.commit()
        return str(row[0]) if row is not None else None

    async def retry_queue_job(self, job_id: int) -> bool:
        """Re-queue a failed, cancelled, or aborted Procrastinate job."""
        async with self._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                if not await self._has_procrastinate_jobs_table(cur):
                    return False
                await cur.execute(
                    """
                    UPDATE procrastinate_jobs
                    SET status = 'todo', abort_requested = false
                    WHERE id = %s AND status IN ('failed', 'cancelled', 'aborted')
                    RETURNING task_name, args
                    """,
                    (job_id,),
                )
                row = await cur.fetchone()
                if row is None:
                    return False
                task_name = str(row[0] or "")
                args_val = row[1] if isinstance(row[1], dict) else {}
                if (
                    task_name == "llm_proxy.index_notebook_source"
                    and isinstance(args_val.get("notebook_id"), int)
                    and isinstance(args_val.get("source_id"), int)
                ):
                    await cur.execute(
                        """
                        UPDATE llm_notebook_sources
                        SET indexing_status = 'refining'
                        WHERE notebook_id = %s AND id = %s
                        """,
                        (args_val["notebook_id"], args_val["source_id"]),
                    )
            await conn.commit()
        return True

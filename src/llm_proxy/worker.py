"""Procrastinate batch worker, schema initializer, and task executor for llm-proxy."""

import asyncio
import contextlib
import logging
import tempfile
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import procrastinate
from psycopg import errors as pg_errors

from llm_proxy.config import Settings, load_settings
from llm_proxy.crypto import create_secret_box
from llm_proxy.db import Database, select_instance_for_model
from llm_proxy.dispatch import acquire_and_prepare_upstream
from llm_proxy.models import (
    LLMProxyError,
    NodeBootTimeoutError,
    NodeNotFoundError,
    SecretDecryptionError,
    sanitize_error_text,
    sanitize_model_name,
    validate_proxy_subpath,
)
from llm_proxy.net import build_upstream_client
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.wol import PowerManager

logger = logging.getLogger(__name__)

WORKER_HEARTBEAT_PATH = Path(tempfile.gettempdir()) / "llm_proxy_worker.heartbeat"


async def _worker_heartbeat_loop(
    heartbeat_path: Path = WORKER_HEARTBEAT_PATH,
    *,
    interval_seconds: float = 10.0,
) -> None:
    """Periodically touch the worker heartbeat file for container healthchecks."""
    try:
        while True:
            heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            heartbeat_path.touch()
            await asyncio.sleep(interval_seconds)
    finally:
        heartbeat_path.unlink(missing_ok=True)


@dataclass(frozen=True)
class WorkerRuntime:
    """Explicit dependency container bound to Procrastinate batch task execution."""

    db: DatabaseProtocol
    power_manager: PowerManagerProtocol
    http_client: httpx.AsyncClient


def create_procrastinate_app(
    database_url: str,
    *,
    runtime: WorkerRuntime | None = None,
    settings: Settings | None = None,
) -> procrastinate.App:
    """Configure and return the Procrastinate application with PsycopgConnector."""
    proc_app = procrastinate.App(
        connector=procrastinate.PsycopgConnector(conninfo=database_url),
    )

    @proc_app.task(name="llm_proxy.execute_batch_request", queue="llm_batch")
    async def _execute_batch_task(
        request_id: int,
        node_name: str,
        path: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if runtime is None:
            raise RuntimeError("Worker runtime is not initialized")
        return await execute_batch_request(
            request_id,
            node_name,
            path,
            payload,
            db=runtime.db,
            power_manager=runtime.power_manager,
            http_client=runtime.http_client,
        )

    @proc_app.task(name="llm_proxy.index_notebook_source", queue="llm_notebooks")
    async def _index_notebook_source_task(
        notebook_id: int,
        source_id: int,
    ) -> str:
        from llm_proxy.notebooks_rag import index_notebook_source_job

        if runtime is None:
            raise RuntimeError("Worker runtime is not initialized")
        resolved_settings = settings if settings is not None else load_settings()
        return await index_notebook_source_job(
            notebook_id,
            source_id,
            db=runtime.db,
            power_manager=runtime.power_manager,
            http_client=runtime.http_client,
            settings=resolved_settings,
        )

    @proc_app.periodic(cron="*/15 * * * *")
    @proc_app.task(
        name="llm_proxy.sweep_failed_notebook_sources", queue="llm_notebooks"
    )
    async def _sweep_failed_notebook_sources_task(timestamp: int) -> int:
        from llm_proxy.notebooks_rag import sweep_failed_notebook_sources

        if runtime is None:
            raise RuntimeError("Worker runtime is not initialized")
        resolved_settings = settings if settings is not None else load_settings()
        return await sweep_failed_notebook_sources(
            db=runtime.db,
            power_manager=runtime.power_manager,
            http_client=runtime.http_client,
            settings=resolved_settings,
            limit=10,
        )

    return proc_app


async def ensure_procrastinate_schema(
    proc_app: procrastinate.App,
    db: Any,
) -> None:
    """Apply Procrastinate schema once if procrastinate_jobs does not yet exist."""
    require_pool = getattr(db, "_require_pool", None)
    if require_pool is None:
        return
    async with require_pool().connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT to_regclass('public.procrastinate_jobs')")
        row = await cur.fetchone()
    if row is not None and row[0] is not None:
        return
    with contextlib.suppress(pg_errors.DuplicateTable, pg_errors.DuplicateObject):
        await proc_app.schema_manager.apply_schema_async()


async def execute_batch_request(
    request_id: int,
    node_name: str,
    path: str,
    payload: dict[str, Any],
    *,
    db: DatabaseProtocol | None = None,
    power_manager: PowerManagerProtocol | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Execute a queued batch LLM request while holding a DB activity lease."""
    if db is None or power_manager is None or http_client is None:
        raise RuntimeError(
            "Worker dependencies (db, power_manager, http_client) are not initialized"
        )

    path = validate_proxy_subpath(path, require_v1_prefix=True)
    req_record = await db.get_request(request_id)
    if req_record is not None and req_record.status not in {"queued", "waking"}:
        logger.info(
            "Skipping batch request %s with non-queued status=%s",
            request_id,
            req_record.status,
        )
        return {"skipped": True, "status": req_record.status}

    claim_fn = getattr(db, "claim_queued_request", None)
    if req_record is not None and claim_fn is not None:
        if not await claim_fn(request_id):
            latest = await db.get_request(request_id)
            latest_status = latest.status if latest is not None else "cancelled"
            logger.info(
                "Skipping cancelled batch request %s (status=%s)",
                request_id,
                latest_status,
            )
            return {"skipped": True, "status": latest_status}
    else:
        await db.mark_request_running(request_id)

    node = await db.get_node(node_name)
    if node is None:
        err_msg = f"Unknown node: {node_name}"
        await db.complete_request(request_id, status="failed", error=err_msg)
        raise NodeNotFoundError(err_msg)

    model = sanitize_model_name(str(payload.get("model", "")))
    persisted_inst_name = req_record.instance_name if req_record is not None else ""
    instance = None
    if persisted_inst_name:
        candidate = await db.get_instance(persisted_inst_name)
        if candidate is not None and candidate.enabled:
            instance = candidate
    if instance is None:
        instances = await db.list_instances(node_name=node.node_name)
        instance = select_instance_for_model(instances, model, node.llm_base_url)

    async with AsyncExitStack() as slot_stack:
        try:
            prepared = await acquire_and_prepare_upstream(
                slot_stack,
                db=db,
                power_manager=power_manager,
                node=node,
                instance=instance,
                path=path,
                model=model,
                lease_owner="worker",
                request_id=request_id,
                use_memory_queue=False,
            )
        except NodeBootTimeoutError as exc:
            await db.complete_request(request_id, status="timeout", error=str(exc))
            raise
        except SecretDecryptionError as exc:
            await db.complete_request(request_id, status="failed", error=str(exc))
            raise

        target = prepared.target
        outbound_payload = {**payload, "stream": False}
        if "model" in outbound_payload and target.upstream_model:
            outbound_payload["model"] = target.upstream_model

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if target.auth_header:
            headers["Authorization"] = target.auth_header

        try:
            resp = await http_client.post(
                target.target_url, headers=headers, json=outbound_payload
            )
        except httpx.TimeoutException as exc:
            await db.complete_request(request_id, status="timeout", error=str(exc))
            raise
        except httpx.HTTPError as exc:
            await db.complete_request(request_id, status="failed", error=str(exc))
            raise

        if resp.status_code >= 400:
            err_msg = sanitize_error_text(
                f"Upstream HTTP {resp.status_code}: {resp.text[:500]}"
            )
            await db.complete_request(request_id, status="failed", error=err_msg)
            raise LLMProxyError(err_msg)

        try:
            response_json = resp.json()
        except ValueError as exc:
            err_msg = f"Invalid JSON response from upstream: {exc}"
            await db.complete_request(request_id, status="failed", error=err_msg)
            raise LLMProxyError(err_msg) from exc

        if not isinstance(response_json, dict):
            response_json = {"result": response_json}
        elif isinstance(response_json.get("model"), str):
            response_json["model"] = sanitize_model_name(response_json["model"])

        await db.complete_request(
            request_id,
            status="completed",
            response_json=response_json,
        )
        return response_json


async def run_worker(settings: Settings | None = None) -> None:
    """Initialize Postgres, Procrastinate schema, and run the llm_batch worker loop."""
    resolved_settings = settings if settings is not None else load_settings()
    secret_box = create_secret_box(resolved_settings)
    db = Database(resolved_settings.database_url, secret_box=secret_box)
    http_client = build_upstream_client(
        resolved_settings,
        timeout=httpx.Timeout(300.0, connect=10.0),
    )
    pm = PowerManager(db, http_client, resolved_settings)

    await db.open()
    try:
        await db.run_migrations()
        runtime = WorkerRuntime(db=db, power_manager=pm, http_client=http_client)
        proc_app = create_procrastinate_app(
            resolved_settings.database_url,
            runtime=runtime,
            settings=resolved_settings,
        )
        async with proc_app.open_async():
            await ensure_procrastinate_schema(proc_app, db)
            heartbeat_task = asyncio.create_task(_worker_heartbeat_loop())
            logger.info(
                "Starting llm-proxy Procrastinate worker (queues=llm_batch,llm_notebooks, concurrency=%d)",
                resolved_settings.worker_concurrency,
            )
            try:
                await proc_app.run_worker_async(
                    queues=["llm_batch", "llm_notebooks"],
                    concurrency=resolved_settings.worker_concurrency,
                )
            finally:
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
    finally:
        await http_client.aclose()
        await db.close()


def main() -> None:
    """Entrypoint for the llm-proxy batch worker."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s: %(name)s: %(message)s",
    )
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()

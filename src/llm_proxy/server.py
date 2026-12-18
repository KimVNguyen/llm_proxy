"""FastAPI application factory, lifespan wiring, and health endpoint for llm-proxy."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, status
from fastapi.responses import JSONResponse

from llm_proxy.app_state import AppState
from llm_proxy.config import Settings, load_settings
from llm_proxy.crypto import create_secret_box
from llm_proxy.db import Database, NodeSelector
from llm_proxy.middleware import (
    BodySizeLimitMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from llm_proxy.models import validate_host_input
from llm_proxy.net import build_upstream_client
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.routes import batch, mcp, nodes, notebooks, openai_proxy, sessions
from llm_proxy.ui import StatusSnapshotCache, mount_ui
from llm_proxy.wol import PowerManager
from llm_proxy.worker import create_procrastinate_app, ensure_procrastinate_schema

logger = logging.getLogger(__name__)
_pkg_logger = logging.getLogger("llm_proxy")
if not _pkg_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s: %(name)s: %(message)s"))
    _pkg_logger.addHandler(_handler)
    _pkg_logger.setLevel(logging.INFO)


def create_app(
    *,
    settings: Settings | None = None,
    db: DatabaseProtocol | None = None,
    power_manager: PowerManagerProtocol | None = None,
    http_client: httpx.AsyncClient | None = None,
    batch_enqueue_fn: Callable[..., Awaitable[int]] | None = None,
    notebook_index_enqueue_fn: Callable[..., Awaitable[int]] | None = None,
    mount_ui_app: bool = False,
) -> FastAPI:
    """Construct and wire the llm-proxy FastAPI application."""
    resolved_settings = settings if settings is not None else load_settings()
    owns_db = db is None
    owns_http = http_client is None

    secret_box = create_secret_box(resolved_settings)
    resolved_db = (
        db
        if db is not None
        else Database(resolved_settings.database_url, secret_box=secret_box)
    )
    resolved_http = (
        http_client
        if http_client is not None
        else build_upstream_client(
            resolved_settings,
            timeout=httpx.Timeout(
                resolved_settings.upstream_read_timeout_seconds, connect=10.0
            ),
        )
    )
    resolved_pm = (
        power_manager
        if power_manager is not None
        else PowerManager(resolved_db, resolved_http, resolved_settings)
    )
    status_cache = StatusSnapshotCache()
    proc_app = (
        create_procrastinate_app(resolved_settings.database_url)
        if owns_db and batch_enqueue_fn is None
        else None
    )
    resolved_enqueue_fn = batch_enqueue_fn
    resolved_nb_enqueue_fn = notebook_index_enqueue_fn
    if proc_app is not None:

        async def _defer_batch_job(
            request_id: int,
            node_name: str,
            path: str,
            payload: dict[str, Any],
        ) -> int:
            return int(
                await proc_app.tasks["llm_proxy.execute_batch_request"].defer_async(
                    request_id=request_id,
                    node_name=node_name,
                    path=path,
                    payload=payload,
                )
            )

        async def _defer_notebook_index(notebook_id: int, source_id: int) -> int:
            return int(
                await proc_app.tasks["llm_proxy.index_notebook_source"].defer_async(
                    notebook_id=notebook_id,
                    source_id=source_id,
                )
            )

        resolved_enqueue_fn = _defer_batch_job
        if resolved_nb_enqueue_fn is None:
            resolved_nb_enqueue_fn = _defer_notebook_index

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        idle_task: asyncio.Task[None] | None = None
        status_task: asyncio.Task[None] | None = None
        model_sync_task: asyncio.Task[None] | None = None
        async with AsyncExitStack() as stack:
            if owns_db:
                await resolved_db.open()
                await resolved_db.run_migrations()
                if hasattr(resolved_db, "rotate_instance_api_keys"):
                    rotated_keys = await resolved_db.rotate_instance_api_keys()
                    if rotated_keys:
                        logger.info(
                            "Rotated %d stored instance API key(s) to primary HKDF key",
                            rotated_keys,
                        )
                if hasattr(resolved_db, "sanitize_stored_instance_models"):
                    await resolved_db.sanitize_stored_instance_models()
                if hasattr(resolved_db, "mark_stale_streaming_messages_stopped"):
                    await resolved_db.mark_stale_streaming_messages_stopped()
                for stored_node in await resolved_db.list_nodes():
                    try:
                        validate_host_input(stored_node.host)
                    except ValueError as exc:
                        logger.warning(
                            "Stored node %s has invalid host %r: %s",
                            stored_node.node_name,
                            stored_node.host,
                            exc,
                        )
                if proc_app is not None:
                    await stack.enter_async_context(proc_app.open_async())
                    await ensure_procrastinate_schema(proc_app, resolved_db)

                async def _idle_shutdown_loop() -> None:
                    while True:
                        await asyncio.sleep(
                            float(resolved_settings.idle_check_interval_seconds)
                        )
                        try:
                            await resolved_pm.check_and_poweroff_idle_nodes()
                        except Exception:
                            logger.exception("Error during idle-shutdown check")

                async def _status_poll_loop() -> None:
                    while True:
                        try:
                            nodes_list, instances_list = await asyncio.gather(
                                resolved_db.list_nodes(),
                                resolved_db.list_instances(),
                            )
                            await status_cache.refresh_all(
                                nodes_list,
                                resolved_pm,
                                instances=instances_list,
                                ping_only_if_ssh_closed=True,
                            )
                        except Exception:
                            logger.exception("Error during background node status poll")
                        await asyncio.sleep(5.0)

                async def _model_sync_loop() -> None:
                    while True:
                        try:
                            await resolved_pm.sync_instance_models()
                        except Exception:
                            logger.exception("Error during instance model sync")
                        try:
                            if hasattr(resolved_db, "prune_old_requests"):
                                await resolved_db.prune_old_requests(
                                    retention_days=resolved_settings.request_log_retention_days,
                                    max_rows=resolved_settings.request_log_max_rows,
                                )
                        except Exception:
                            logger.exception("Error pruning old request logs")
                        await asyncio.sleep(3600.0)

                idle_task = asyncio.create_task(_idle_shutdown_loop())
                status_task = asyncio.create_task(_status_poll_loop())
                model_sync_task = asyncio.create_task(_model_sync_loop())
            try:
                yield
            finally:
                for task in (idle_task, status_task, model_sync_task):
                    if task is not None:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                for task in list(getattr(_app.state, "mcp_sync_tasks", ())):
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                if owns_http:
                    await resolved_http.aclose()
                if owns_db:
                    await resolved_db.close()

    docs_enabled = not resolved_settings.ui_require_auth
    fastapi_app = FastAPI(
        title="llm-proxy",
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    node_selector = NodeSelector(resolved_db)
    fastapi_app.state.container = AppState(
        settings=resolved_settings,
        db=resolved_db,
        http_client=resolved_http,
        power_manager=resolved_pm,
        batch_enqueue_fn=resolved_enqueue_fn,
        node_selector=node_selector,
        status_cache=status_cache,
    )
    fastapi_app.state.settings = resolved_settings
    fastapi_app.state.db = resolved_db
    fastapi_app.state.http_client = resolved_http
    fastapi_app.state.power_manager = resolved_pm
    fastapi_app.state.batch_enqueue_fn = resolved_enqueue_fn
    fastapi_app.state.notebook_index_enqueue_fn = resolved_nb_enqueue_fn
    fastapi_app.state.node_selector = node_selector
    fastapi_app.state.status_cache = status_cache

    ui_prefix = "/" + resolved_settings.ui_mount_path.strip("/")
    if ui_prefix == "/":
        ui_prefix = "/ui"
    # Last added is outermost: headers wrap everything, then rate limit, then body size.
    fastapi_app.add_middleware(
        BodySizeLimitMiddleware,
        api_limit=resolved_settings.max_request_body_bytes,
        ui_limit=resolved_settings.max_ui_body_bytes,
        ui_prefix=ui_prefix,
    )
    fastapi_app.add_middleware(
        RateLimitMiddleware,
        api_per_minute=resolved_settings.rate_limit_api_per_minute,
        ui_per_minute=resolved_settings.rate_limit_ui_per_minute,
        ui_prefix=ui_prefix,
    )
    fastapi_app.add_middleware(SecurityHeadersMiddleware)

    @fastapi_app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Return service liveness status."""
        return {"status": "ok"}

    @fastapi_app.get("/readyz")
    async def readyz() -> JSONResponse:
        """Return service readiness status after verifying database and optional sidecars."""
        healthy = await resolved_db.check_health()
        checks: dict[str, str] = {}
        if resolved_settings.sandbox_url.strip():
            try:
                sb_resp = await resolved_http.get(
                    f"{resolved_settings.sandbox_url.rstrip('/')}/healthz", timeout=2.0
                )
                checks["sandbox"] = "ok" if sb_resp.status_code == 200 else "degraded"
            except httpx.HTTPError:
                checks["sandbox"] = "unreachable"
        if resolved_settings.browser_sandbox_url.strip():
            try:
                br_resp = await resolved_http.get(
                    f"{resolved_settings.browser_sandbox_url.rstrip('/')}/healthz",
                    timeout=2.0,
                )
                checks["browser_sandbox"] = (
                    "ok" if br_resp.status_code == 200 else "degraded"
                )
            except httpx.HTTPError:
                checks["browser_sandbox"] = "unreachable"
        if not healthy:
            payload: dict[str, Any] = {"status": "not_ready", "database": "unreachable"}
            if checks:
                payload["checks"] = {"database": "unreachable", **checks}
            return JSONResponse(
                payload,
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        ok_payload: dict[str, Any] = {"status": "ready", "database": "ok"}
        if checks:
            ok_payload["checks"] = {"database": "ok", **checks}
        return JSONResponse(ok_payload)

    fastapi_app.include_router(nodes.router)
    fastapi_app.include_router(mcp.router)
    fastapi_app.include_router(notebooks.router)
    fastapi_app.include_router(sessions.router)
    fastapi_app.include_router(openai_proxy.router)
    fastapi_app.include_router(batch.router)

    if mount_ui_app:
        mount_ui(
            fastapi_app,
            db=resolved_db,
            power_manager=resolved_pm,
            settings=resolved_settings,
            batch_enqueue_fn=resolved_enqueue_fn,
        )

    return fastapi_app


app = create_app(settings=Settings(), mount_ui_app=True)

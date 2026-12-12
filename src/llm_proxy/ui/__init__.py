"""Stateless FastAPI + Jinja2 + HTMX dashboard package entrypoint."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.security import require_ui_auth, require_ui_csrf
from llm_proxy.ui.chat_service import (
    ChatStreamManager,
    estimate_tokens,
    select_context_window,
)
from llm_proxy.ui.controller import (
    UIController,
    format_idle_countdown,
    summarize_request_row,
)
from llm_proxy.ui.routes_chat import build_chat_context, register_chat_routes
from llm_proxy.ui.routes_logs import (
    build_batch_context,
    build_requests_context,
    register_logs_routes,
)
from llm_proxy.ui.routes_mcp import build_mcp_context, register_mcp_routes
from llm_proxy.ui.routes_nodes import build_nodes_context, register_nodes_routes
from llm_proxy.ui.routes_notebooks import (
    build_notebooks_context,
    register_notebooks_routes,
)
from llm_proxy.ui.sidebar import build_sidebar_context
from llm_proxy.ui.status_cache import StatusSnapshotCache

_UI_ROOT_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = _UI_ROOT_DIR / "templates"
STATIC_DIR = _UI_ROOT_DIR / "static"


def mount_ui(
    app: FastAPI,
    *,
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    settings: Settings,
    batch_enqueue_fn: Callable[..., Awaitable[int]] | None = None,
) -> None:
    """Mount the Jinja2 + HTMX dashboard onto FastAPI at settings.ui_mount_path."""
    status_cache = getattr(app.state, "status_cache", None)
    if status_cache is None:
        status_cache = StatusSnapshotCache()
        app.state.status_cache = status_cache
    chat_manager = getattr(app.state, "chat_manager", None)
    if chat_manager is None:
        chat_manager = ChatStreamManager()
        app.state.chat_manager = chat_manager
    node_selector = getattr(app.state, "node_selector", None)
    if node_selector is None:
        node_selector = NodeSelector(db)
        app.state.node_selector = node_selector
    controller = UIController(
        db,
        power_manager,
        batch_enqueue_fn=batch_enqueue_fn,
        status_cache=status_cache,
        node_selector=node_selector,
        allow_loopback_upstreams=settings.allow_loopback_upstreams,
    )
    mount_path = "/" + settings.ui_mount_path.strip("/")
    if mount_path == "/":
        mount_path = "/ui"

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.mount(f"{mount_path}/static", StaticFiles(directory=str(STATIC_DIR)), name="ui-static")

    router = APIRouter(
        prefix=mount_path,
        include_in_schema=False,
        dependencies=[Depends(require_ui_auth), Depends(require_ui_csrf)],
    )

    @app.get("/", include_in_schema=False)
    async def ui_root_redirect() -> RedirectResponse:
        return RedirectResponse(url=f"{mount_path}/", status_code=307)

    @router.get("", response_class=HTMLResponse)
    @router.get("/", response_class=HTMLResponse)
    async def dashboard_page(
        request: Request,
        tab: str = "chat",
        conversation_id: int | None = None,
        notebook_id: int | None = None,
    ) -> HTMLResponse:
        active_tab = (
            tab if tab in {"chat", "nodes", "requests", "batch", "mcp", "notebooks"} else "chat"
        )
        context: dict[str, Any] = {
            "mount_path": mount_path,
            "active_tab": active_tab,
            "default_broadcast_ip": settings.default_broadcast_ip,
            "nodes": [],
            "node_items": [],
            "active_leases": [],
            "conversations": [],
            "chat_limit": 50,
            "chat_query": "",
            "chat_has_more": False,
            "active_conversation": None,
            "messages": [],
            "model_options": [],
            "node_status_map": {},
            "mcp_servers": [],
            "notebooks": [],
            "active_notebook": None,
            "notebook_sources": [],
            "notebook_notes": [],
            "batch_jobs": [],
            "batch_model_options": [],
            "default_batch_model": "",
            "batch_form": None,
            "batch_error": None,
            "batch_message": None,
            "form_values": None,
            "error": None,
            "message": None,
        }
        if active_tab == "nodes":
            context.update(
                await build_nodes_context(
                    db,
                    power_manager,
                    controller,
                    settings,
                    mount_path=mount_path,
                )
            )
            context.update(await build_sidebar_context(db))
        elif active_tab == "chat":
            context.update(
                await build_chat_context(
                    db,
                    conversation_id,
                    mount_path=mount_path,
                    status_cache=status_cache,
                )
            )
        elif active_tab == "requests":
            context.update(
                await build_requests_context(
                    db,
                    mount_path=mount_path,
                    node_name=None,
                    status=None,
                )
            )
            context.update(await build_sidebar_context(db))
        elif active_tab == "batch":
            context.update(await build_batch_context(db, mount_path=mount_path))
            context.update(await build_sidebar_context(db))
        elif active_tab == "mcp":
            context.update(await build_mcp_context(db, settings, mount_path=mount_path))
            context.update(await build_sidebar_context(db))
        elif active_tab == "notebooks":
            context.update(
                await build_notebooks_context(
                    db,
                    mount_path=mount_path,
                    notebook_id=notebook_id,
                )
            )
        return templates.TemplateResponse(request=request, name="base.html", context=context)

    register_nodes_routes(
        router,
        db=db,
        power_manager=power_manager,
        controller=controller,
        settings=settings,
        templates=templates,
        mount_path=mount_path,
    )
    register_logs_routes(
        router,
        db=db,
        controller=controller,
        templates=templates,
        mount_path=mount_path,
    )
    register_chat_routes(
        router,
        db=db,
        power_manager=power_manager,
        chat_manager=chat_manager,
        settings=settings,
        templates=templates,
        mount_path=mount_path,
    )
    register_mcp_routes(
        router,
        db=db,
        settings=settings,
        templates=templates,
        mount_path=mount_path,
    )
    register_notebooks_routes(
        router,
        db=db,
        power_manager=power_manager,
        settings=settings,
        templates=templates,
        mount_path=mount_path,
    )

    app.include_router(router)


__all__ = [
    "STATIC_DIR",
    "TEMPLATES_DIR",
    "ChatStreamManager",
    "StatusSnapshotCache",
    "UIController",
    "estimate_tokens",
    "format_idle_countdown",
    "mount_ui",
    "select_context_window",
    "summarize_request_row",
]

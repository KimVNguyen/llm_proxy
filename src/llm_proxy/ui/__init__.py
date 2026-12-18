"""Stateless FastAPI + Jinja2 + HTMX dashboard package entrypoint."""

import asyncio
import hashlib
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
    build_queues_context,
    build_requests_context,
    register_logs_routes,
)
from llm_proxy.ui.routes_mcp import build_mcp_context, register_mcp_routes
from llm_proxy.ui.routes_nodes import build_nodes_context, register_nodes_routes
from llm_proxy.ui.routes_notebooks import (
    build_notebooks_context,
    register_notebooks_routes,
)
from llm_proxy.ui.routes_workspaces import (
    WsTicketStore,
    build_workspace_ws_router,
    register_workspace_routes,
)
from llm_proxy.ui.sidebar import build_sidebar_context
from llm_proxy.ui.status_cache import StatusSnapshotCache

_UI_ROOT_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = _UI_ROOT_DIR / "templates"
STATIC_DIR = _UI_ROOT_DIR / "static"


def build_static_asset_hashes(static_dir: Path = STATIC_DIR) -> dict[str, str]:
    """Compute 8-char SHA-256 cache-busting tokens for top-level files in static_dir."""
    hashes: dict[str, str] = {}
    if not static_dir.is_dir():
        return hashes
    root = static_dir.resolve()
    for entry in sorted(static_dir.iterdir()):
        if not entry.is_file():
            continue
        try:
            resolved = entry.resolve()
            if not resolved.is_relative_to(root):
                continue
            digest = hashlib.sha256(resolved.read_bytes()).hexdigest()[:8]
        except OSError:
            continue
        hashes[entry.name] = digest
    return hashes


def make_static_url_helper(
    mount_path: str,
    hashes: dict[str, str],
) -> Callable[[str], str]:
    """Return a Jinja2 helper mapping a static filename to its hashed URL."""
    prefix = mount_path.rstrip("/")

    def _static_url(filename: str) -> str:
        clean = filename.lstrip("/")
        digest = hashes.get(clean)
        if digest:
            return f"{prefix}/static/{clean}?v={digest}"
        return f"{prefix}/static/{clean}"

    return _static_url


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
    templates.env.globals["static_url"] = make_static_url_helper(
        mount_path, build_static_asset_hashes(STATIC_DIR)
    )
    app.mount(
        f"{mount_path}/static", StaticFiles(directory=str(STATIC_DIR)), name="ui-static"
    )

    router = APIRouter(
        prefix=mount_path,
        include_in_schema=False,
        dependencies=[Depends(require_ui_auth), Depends(require_ui_csrf)],
    )

    @app.get("/", include_in_schema=False)
    async def ui_root_redirect() -> RedirectResponse:
        return RedirectResponse(url=f"{mount_path}/", status_code=307)

    _SETTINGS_SECTIONS = {"general", "nodes", "requests", "batch", "queues", "mcp"}

    async def _load_settings_context(section: str) -> dict[str, Any]:
        resolved = section if section in _SETTINGS_SECTIONS else "general"
        ctx: dict[str, Any] = {
            "mount_path": mount_path,
            "active_tab": "settings",
            "settings_section": resolved,
            "default_broadcast_ip": settings.default_broadcast_ip,
        }
        if resolved == "nodes":
            ctx.update(
                await build_nodes_context(
                    db,
                    power_manager,
                    controller,
                    settings,
                    mount_path=mount_path,
                )
            )
        elif resolved == "requests":
            ctx.update(
                await build_requests_context(
                    db,
                    mount_path=mount_path,
                    node_name=None,
                    status=None,
                )
            )
        elif resolved == "batch":
            ctx.update(await build_batch_context(db, mount_path=mount_path))
        elif resolved == "queues":
            ctx.update(await build_queues_context(db, mount_path=mount_path))
        elif resolved == "mcp":
            ctx.update(await build_mcp_context(db, settings, mount_path=mount_path))
        return ctx

    @router.get("", response_class=HTMLResponse)
    @router.get("/", response_class=HTMLResponse)
    async def dashboard_page(
        request: Request,
        tab: str = "chat",
        section: str = "general",
        conversation_id: int | None = None,
        notebook_id: int | None = None,
        workspace_id: int | None = None,
        view: str = "chat",
    ) -> HTMLResponse:
        active_tab = (
            tab
            if tab
            in {
                "chat",
                "settings",
                "nodes",
                "requests",
                "batch",
                "mcp",
                "notebooks",
                "workspace",
            }
            else "chat"
        )
        context: dict[str, Any] = {
            "mount_path": mount_path,
            "active_tab": active_tab,
            "settings_section": "general",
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
            "builtin_tool_options": [],
            "notebooks": [],
            "active_notebook": None,
            "notebook_sources": [],
            "notebook_notes": [],
            "notebook_conversations": [],
            "notebook_view": "chat",
            "batch_jobs": [],
            "batch_model_options": [],
            "workspaces": [],
            "active_workspace_id": workspace_id,
            "default_batch_model": "",
            "batch_form": None,
            "batch_error": None,
            "batch_message": None,
            "form_values": None,
            "error": None,
            "message": None,
        }
        if active_tab == "settings" or active_tab in {
            "nodes",
            "requests",
            "batch",
            "mcp",
        }:
            target_section = section if active_tab == "settings" else active_tab
            settings_ctx, sb_ctx = await asyncio.gather(
                _load_settings_context(target_section),
                build_sidebar_context(db),
            )
            context.update(settings_ctx)
            context["active_tab"] = active_tab
            context.update(sb_ctx)
        elif active_tab == "chat":
            context.update(
                await build_chat_context(
                    db,
                    conversation_id,
                    mount_path=mount_path,
                    status_cache=status_cache,
                    settings=settings,
                )
            )
        elif active_tab == "notebooks":
            context.update(
                await build_notebooks_context(
                    db,
                    mount_path=mount_path,
                    notebook_id=notebook_id,
                    conversation_id=conversation_id,
                    view=view,
                )
            )
        elif active_tab == "workspace":
            from llm_proxy.ui.routes_workspaces import pick_default_strata_model

            ws_ctx, sb_ctx = await asyncio.gather(
                build_chat_context(
                    db,
                    None,
                    mount_path=mount_path,
                    status_cache=status_cache,
                    settings=settings,
                ),
                build_sidebar_context(db),
            )
            context.update(ws_ctx)
            context.update(sb_ctx)
            context["active_tab"] = "workspace"
            context["default_agent_model"] = pick_default_strata_model(
                ws_ctx.get("model_options", [])
            )
            context["agent_allow_terminal"] = settings.agent_allow_terminal
            context["workspaces"] = sb_ctx.get("workspaces", [])
        return templates.TemplateResponse(
            request=request, name="base.html", context=context
        )

    @router.get("/partials/settings", response_class=HTMLResponse)
    async def partial_settings(
        request: Request, section: str = "general"
    ) -> HTMLResponse:
        """Render the unified Settings workspace with the requested sidebar section."""
        ctx = await _load_settings_context(section)
        return templates.TemplateResponse(
            request=request, name="_settings_panel.html", context=ctx
        )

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
    ws_ticket_store = getattr(app.state, "ws_ticket_store", None)
    if ws_ticket_store is None:
        ws_ticket_store = WsTicketStore()
        app.state.ws_ticket_store = ws_ticket_store
    register_workspace_routes(
        router,
        db=db,
        settings=settings,
        ticket_store=ws_ticket_store,
        templates=templates,
        status_cache=status_cache,
        mount_path=mount_path,
    )

    app.include_router(router)
    app.include_router(
        build_workspace_ws_router(
            db=db,
            settings=settings,
            ticket_store=ws_ticket_store,
            mount_path=mount_path,
        )
    )


__all__ = [
    "STATIC_DIR",
    "TEMPLATES_DIR",
    "ChatStreamManager",
    "StatusSnapshotCache",
    "UIController",
    "build_static_asset_hashes",
    "estimate_tokens",
    "format_idle_countdown",
    "make_static_url_helper",
    "mount_ui",
    "select_context_window",
    "summarize_request_row",
]

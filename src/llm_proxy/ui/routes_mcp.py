"""HTMX UI routes for MCP tool server registration, discovery sync, and deletion."""

import asyncio
import logging
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from llm_proxy.config import Settings
from llm_proxy.db import normalize_node_name
from llm_proxy.mcp_client import McpClientError, list_mcp_tools
from llm_proxy.models import (
    McpServerUpsertRequest,
    McpTransport,
    validate_mcp_server_upsert_request,
)
from llm_proxy.protocols import DatabaseProtocol
from llm_proxy.security import actor_from_request


async def build_mcp_context(
    db: DatabaseProtocol,
    settings: Settings,
    *,
    mount_path: str,
    error: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Assemble Jinja2 template context for the MCP Tools tab."""
    return {
        "mount_path": mount_path,
        "mcp_servers": await db.list_mcp_servers(),
        "mcp_allow_stdio": settings.mcp_allow_stdio,
        "mcp_error": error,
        "mcp_message": message,
    }


def _parse_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def register_mcp_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    settings: Settings,
    templates: Jinja2Templates,
    mount_path: str,
) -> None:
    """Register MCP Tools management partial routes on the UI router."""
    logger = logging.getLogger(__name__)

    def _schedule_mcp_auto_sync(request: Request, server_name: str) -> None:
        http_client = getattr(request.app.state, "http_client", None)
        if http_client is None or getattr(http_client, "is_closed", False):
            return
        sync_tasks: set[asyncio.Task[None]] | None = getattr(
            request.app.state, "mcp_sync_tasks", None
        )
        if sync_tasks is None:
            sync_tasks = set()
            request.app.state.mcp_sync_tasks = sync_tasks
        if len(sync_tasks) >= 16:
            return

        async def _auto_sync() -> None:
            try:
                if getattr(http_client, "is_closed", False):
                    return
                server = await db.get_mcp_server(server_name)
                if server is None or not server.enabled:
                    return
                api_key = (
                    await db.get_mcp_server_api_key(server_name)
                    if server.has_api_key
                    else ""
                )
                tools = await asyncio.wait_for(
                    list_mcp_tools(
                        server,
                        api_key=api_key,
                        http_client=http_client,
                        timeout_seconds=min(settings.mcp_tool_timeout_seconds, 5.0),
                        allow_stdio=settings.mcp_allow_stdio,
                    ),
                    timeout=5.5,
                )
                await db.set_mcp_server_tools(server_name, tools)
            except (
                McpClientError,
                httpx.HTTPError,
                TimeoutError,
                RuntimeError,
                OSError,
            ) as exc:
                logger.debug(
                    "Background MCP auto-sync skipped for %s: %s",
                    server_name,
                    type(exc).__name__,
                )

        task = asyncio.create_task(_auto_sync())
        sync_tasks.add(task)
        task.add_done_callback(sync_tasks.discard)

    async def _render_panel(
        request: Request,
        *,
        error: str | None = None,
        message: str | None = None,
    ) -> HTMLResponse:
        ctx = await build_mcp_context(
            db,
            settings,
            mount_path=mount_path,
            error=error,
            message=message,
        )
        return templates.TemplateResponse(
            request=request, name="_mcp_panel.html", context=ctx
        )

    @router.get("/partials/mcp", response_class=HTMLResponse)
    async def partial_mcp(request: Request) -> HTMLResponse:
        return await _render_panel(request)

    @router.post("/partials/mcp", response_class=HTMLResponse)
    async def upsert_mcp_partial(request: Request) -> HTMLResponse:
        form = await request.form()
        raw_name = str(form.get("server_name", "")).strip()
        raw_transport = str(form.get("transport", "streamable_http")).strip()
        base_url = str(form.get("base_url", "")).strip()
        command = str(form.get("command", "")).strip()
        raw_args = str(form.get("args", "")).strip()
        env_keys = _parse_csv(str(form.get("env_keys", "")))
        allowed_tools = _parse_csv(str(form.get("allowed_tools", "")))
        enabled = str(form.get("enabled", "")).lower() in {"on", "true", "1", "yes"}
        raw_api_key = form.get("api_key")
        api_key: str | None = (
            str(raw_api_key)
            if raw_api_key is not None and str(raw_api_key) != ""
            else None
        )
        if str(form.get("clear_api_key", "")).lower() in {"on", "true", "1"}:
            api_key = ""

        try:
            server_name = normalize_node_name(raw_name)
        except ValueError as exc:
            return await _render_panel(request, error=str(exc))

        if raw_transport not in {"streamable_http", "sse", "stdio"}:
            return await _render_panel(request, error="Unsupported MCP transport")
        transport: McpTransport = raw_transport  # type: ignore[assignment]

        if transport == "stdio" and not settings.mcp_allow_stdio:
            return await _render_panel(
                request,
                error="stdio MCP transport is disabled by server configuration",
            )

        args = [a for a in raw_args.split() if a] if raw_args else []
        payload = McpServerUpsertRequest(
            transport=transport,
            base_url=base_url,
            command=command,
            args=args,
            env_keys=env_keys,
            enabled=enabled,
            allowed_tools=allowed_tools,
            api_key=api_key,
        )
        try:
            validate_mcp_server_upsert_request(
                payload,
                allow_loopback=settings.allow_loopback_upstreams,
            )
        except ValueError as exc:
            return await _render_panel(request, error=str(exc))

        await db.upsert_mcp_server(server_name, payload)
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="mcp.upsert",
            target=server_name,
            detail=f"transport={transport}",
        )
        if payload.enabled:
            _schedule_mcp_auto_sync(request, server_name)
        return await _render_panel(
            request, message=f"Saved MCP server '{server_name}'."
        )

    @router.post("/partials/mcp/{server_name}/sync", response_class=HTMLResponse)
    async def sync_mcp_partial(server_name: str, request: Request) -> HTMLResponse:
        try:
            normalized = normalize_node_name(server_name)
        except ValueError as exc:
            return await _render_panel(request, error=str(exc))

        server = await db.get_mcp_server(normalized)
        if server is None:
            return await _render_panel(request, error="MCP server not found.")

        api_key = await db.get_mcp_server_api_key(normalized)
        http_client = request.app.state.http_client
        try:
            tools = await list_mcp_tools(
                server,
                api_key=api_key,
                http_client=http_client,
                timeout_seconds=settings.mcp_tool_timeout_seconds,
                allow_stdio=settings.mcp_allow_stdio,
            )
        except McpClientError as exc:
            return await _render_panel(request, error=str(exc))

        await db.set_mcp_server_tools(normalized, tools)
        return await _render_panel(
            request,
            message=f"Synced {len(tools)} tool(s) from '{normalized}'.",
        )

    @router.post("/partials/mcp/{server_name}/delete", response_class=HTMLResponse)
    async def delete_mcp_partial(server_name: str, request: Request) -> HTMLResponse:
        try:
            normalized = normalize_node_name(server_name)
        except ValueError as exc:
            return await _render_panel(request, error=str(exc))

        deleted = await db.delete_mcp_server(normalized)
        if not deleted:
            return await _render_panel(request, error="MCP server not found.")
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="mcp.delete",
            target=normalized,
        )
        return await _render_panel(
            request, message=f"Deleted MCP server '{normalized}'."
        )

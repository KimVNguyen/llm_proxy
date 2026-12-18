"""HTMX UI routes for Nodes, Instances, and Power/Lease controls."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from llm_proxy.config import Settings
from llm_proxy.db import normalize_node_name
from llm_proxy.models import (
    ActiveLeaseError,
    InstanceUpsertRequest,
    LLMProxyError,
    NodeUpsertRequest,
    public_error_message,
    sanitize_model_name,
    validate_host_input,
)
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.security import actor_from_request
from llm_proxy.ui.controller import UIController, format_idle_countdown

logger = logging.getLogger(__name__)


def _ui_error(exc: Exception, action: str) -> str:
    if isinstance(exc, (RuntimeError, OSError)):
        logger.warning("UI %s error: %s", action, exc)
    return public_error_message(exc, fallback="Operation failed; check server logs.")


async def build_nodes_context(
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    controller: UIController,
    settings: Settings,
    *,
    mount_path: str,
    fresh: bool = False,
) -> dict[str, Any]:
    """Assemble Nodes & Power template context from DB and snapshot cache."""
    nodes, instances, metrics, active_leases = await asyncio.gather(
        db.list_nodes(),
        db.list_instances(),
        db.get_node_metrics(),
        db.list_active_leases(),
    )
    if fresh:
        await controller.status_cache.refresh_all(
            nodes, power_manager, instances=instances
        )
    leases_by_node: dict[str, int] = {}
    for lease in active_leases:
        leases_by_node[lease.node_name] = leases_by_node.get(lease.node_name, 0) + 1
    instances_by_node: dict[str, list[dict[str, Any]]] = {}
    for inst in instances:
        if not inst.enabled:
            inst_badge = "Disabled"
            inst_badge_class = "badge-sleeping"
        else:
            inst_healthy = controller.status_cache.get_instance(inst.instance_name)
            if inst_healthy is None:
                inst_badge = "Checking…"
                inst_badge_class = "badge-checking"
            elif inst_healthy:
                inst_badge = "Healthy"
                inst_badge_class = "badge-healthy"
            else:
                inst_badge = "Down"
                inst_badge_class = "badge-sleeping"
        instances_by_node.setdefault(inst.node_name, []).append(
            {
                "instance": inst,
                "badge_text": inst_badge,
                "badge_class": inst_badge_class,
            }
        )
    now = datetime.now(UTC)
    node_items: list[dict[str, Any]] = []
    for node in nodes:
        cached = controller.status_cache.get(node.node_name)
        node_instances = instances_by_node.get(node.node_name, [])
        any_inst_healthy = any(
            item["badge_text"] == "Healthy" for item in node_instances
        )
        if cached is None:
            badge_text = "Checking…"
            badge_class = "badge-checking"
        else:
            online, llm_healthy = cached
            if llm_healthy or any_inst_healthy:
                badge_text = "Healthy"
                badge_class = "badge-healthy"
            elif online:
                badge_text = "Online" if not node_instances else "Online (LLM starting)"
                badge_class = "badge-online"
            else:
                badge_text = "Sleeping"
                badge_class = "badge-sleeping"
        lease_count = leases_by_node.get(node.node_name, 0)
        node_metrics = metrics.get(node.node_name, {})
        last_req = node_metrics.get("last_request_at")
        host_error: str | None = None
        try:
            validate_host_input(node.host)
        except ValueError as exc:
            host_error = str(exc)
        node_items.append(
            {
                "node": node,
                "badge_text": badge_text,
                "badge_class": badge_class,
                "host_error": host_error,
                "instances": node_instances,
                "active_leases": lease_count,
                "countdown": format_idle_countdown(
                    lease_count,
                    node.last_activity_at,
                    node.idle_seconds,
                    now,
                ),
                "total_requests": int(node_metrics.get("total_requests", 0)),
                "active_requests": int(node_metrics.get("active_requests", 0)),
                "failed_requests": int(node_metrics.get("failed_requests", 0)),
                "last_request_at": (
                    last_req.strftime("%Y-%m-%d %H:%M:%S UTC") if last_req else "Never"
                ),
            }
        )
    return {
        "mount_path": mount_path,
        "nodes": nodes,
        "node_items": node_items,
        "active_leases": active_leases,
        "default_broadcast_ip": settings.default_broadcast_ip,
        "instance_form_values": None,
        "instance_error": None,
    }


def register_nodes_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    controller: UIController,
    settings: Settings,
    templates: Jinja2Templates,
    mount_path: str,
) -> None:
    """Register Nodes, Instances, and Power/Lease HTMX endpoints on router."""

    async def _ctx(*, fresh: bool = False) -> dict[str, Any]:
        return await build_nodes_context(
            db,
            power_manager,
            controller,
            settings,
            mount_path=mount_path,
            fresh=fresh,
        )

    async def _render_power(
        request: Request,
        *,
        error: str | None = None,
        message: str | None = None,
        force_shutdown_node: str | None = None,
        fresh: bool = False,
    ) -> HTMLResponse:
        ctx = await _ctx(fresh=fresh)
        ctx.update(
            {
                "form_values": None,
                "error": error,
                "message": message,
                "force_shutdown_node": force_shutdown_node,
            }
        )
        return templates.TemplateResponse(
            request=request,
            name="_nodes_cards.html",
            context=ctx,
        )

    @router.get("/partials/nodes", response_class=HTMLResponse)
    async def nodes_partial(
        request: Request,
        cards_only: int = 0,
        fresh: int = 0,
    ) -> HTMLResponse:
        ctx = await _ctx(fresh=bool(fresh))
        ctx.update({"form_values": None, "error": None, "message": None})
        return templates.TemplateResponse(
            request=request,
            name="_nodes_cards.html" if cards_only else "_nodes_panel.html",
            context=ctx,
        )

    @router.post("/partials/nodes", response_class=HTMLResponse)
    async def save_node_partial(
        request: Request,
        node_name: str = Form(""),
        host: str = Form(""),
        mac_address: str = Form(""),
        broadcast_ip: str = Form(""),
        llm_base_url: str | None = Form(None),
        health_path: str | None = Form(None),
        max_active: str | None = Form(None),
        max_queued: str | None = Form(None),
        idle_seconds: str = Form("900"),
    ) -> HTMLResponse:
        existing = None
        if node_name.strip():
            try:
                existing = await db.get_node(normalize_node_name(node_name))
            except ValueError:
                existing = None

        resolved_url = (
            llm_base_url.strip()
            if llm_base_url is not None
            else (existing.llm_base_url if existing is not None else "")
        )
        resolved_health = (
            (health_path.strip() or "/health")
            if health_path is not None
            else (existing.health_path if existing is not None else "/health")
        )
        resolved_max_active = (
            max_active.strip()
            if max_active is not None and max_active.strip()
            else (str(existing.max_active) if existing is not None else "1")
        )
        resolved_max_queued = (
            max_queued.strip()
            if max_queued is not None and max_queued.strip()
            else (str(existing.max_queued) if existing is not None else "8")
        )
        form_values = {
            "node_name": node_name,
            "host": host,
            "mac_address": mac_address,
            "broadcast_ip": broadcast_ip.strip() or settings.default_broadcast_ip,
            "llm_base_url": resolved_url,
            "health_path": resolved_health,
            "max_active": resolved_max_active,
            "max_queued": resolved_max_queued,
            "idle_seconds": idle_seconds,
        }
        error: str | None = None
        message: str | None = None
        try:
            payload = NodeUpsertRequest(
                host=host.strip(),
                mac_address=mac_address.strip() or None,
                broadcast_ip=form_values["broadcast_ip"],
                llm_base_url=resolved_url,
                health_path=resolved_health,
                max_active=int(resolved_max_active),
                max_queued=int(resolved_max_queued),
                idle_seconds=int(idle_seconds),
            )
            saved = await controller.save_node(node_name, payload)
            await db.record_audit_event(
                actor=actor_from_request(request, settings),
                action="ui.node.upsert",
                target=saved.node_name,
                detail=f"host={saved.host}",
            )
            message = f"Saved node '{saved.node_name}' ({saved.mac_address})."
            form_values = None
        except (
            LLMProxyError,
            ValidationError,
            ValueError,
            RuntimeError,
            OSError,
        ) as exc:
            error = _ui_error(exc, "save_node")

        ctx = await _ctx()
        ctx.update({"form_values": form_values, "error": error, "message": message})
        return templates.TemplateResponse(
            request=request,
            name="_nodes_panel.html",
            context=ctx,
        )

    @router.post("/partials/instances", response_class=HTMLResponse)
    async def save_instance_partial(
        request: Request,
        instance_name: str = Form(""),
        node_name: str = Form(""),
        model_name: str = Form(""),
        llm_base_url: str = Form(""),
        health_path: str = Form("/health"),
        max_active: str = Form("1"),
        max_queued: str = Form("8"),
        enabled: str | None = Form(None),
        api_key: str = Form(""),
        clear_api_key: str | None = Form(None),
    ) -> HTMLResponse:
        instance_form_values = {
            "instance_name": instance_name,
            "node_name": node_name,
            "model_name": model_name,
            "llm_base_url": llm_base_url,
            "health_path": health_path.strip() or "/health",
            "max_active": max_active,
            "max_queued": max_queued,
            "enabled": enabled is not None,
        }
        instance_error: str | None = None
        message: str | None = None
        resolved_api_key: str | None = (
            "" if clear_api_key is not None else (api_key.strip() or None)
        )
        try:
            payload = InstanceUpsertRequest(
                node_name=node_name,
                model_name=sanitize_model_name(model_name),
                llm_base_url=llm_base_url.strip(),
                health_path=instance_form_values["health_path"],
                max_active=int(max_active),
                max_queued=int(max_queued),
                enabled=instance_form_values["enabled"],
                api_key=resolved_api_key,
            )
            saved = await controller.save_instance(instance_name, payload)
            await db.record_audit_event(
                actor=actor_from_request(request, settings),
                action="ui.instance.upsert",
                target=saved.instance_name,
                detail=f"node={saved.node_name}"
                + (
                    ", api_key=cleared"
                    if clear_api_key is not None
                    else (", api_key=updated" if api_key.strip() else "")
                ),
            )
            message = f"Saved instance '{saved.instance_name}' on '{saved.node_name}'."
            instance_form_values = None
        except (
            LLMProxyError,
            ValidationError,
            ValueError,
            RuntimeError,
            OSError,
        ) as exc:
            instance_error = _ui_error(exc, "save_instance")

        ctx = await _ctx(fresh=instance_form_values is None)
        ctx.update(
            {
                "form_values": None,
                "error": None,
                "message": message,
                "instance_form_values": instance_form_values,
                "instance_error": instance_error,
            }
        )
        return templates.TemplateResponse(
            request=request,
            name="_nodes_panel.html",
            context=ctx,
        )

    @router.post("/partials/instances/sync", response_class=HTMLResponse)
    async def sync_instances_partial(request: Request) -> HTMLResponse:
        synced = await power_manager.sync_instance_models()
        message = (
            f"Synced models for {len(synced)} instance(s)."
            if synced
            else "No reachable instances responded to /v1/models."
        )
        ctx = await _ctx()
        ctx.update({"form_values": None, "error": None, "message": message})
        return templates.TemplateResponse(
            request=request,
            name="_nodes_cards.html",
            context=ctx,
        )

    @router.delete("/partials/instances/{instance_name}", response_class=HTMLResponse)
    async def delete_instance_partial(
        request: Request, instance_name: str
    ) -> HTMLResponse:
        error: str | None = None
        message: str | None = None
        try:
            normalized, deleted = await controller.delete_instance(instance_name)
            if deleted:
                await db.record_audit_event(
                    actor=actor_from_request(request, settings),
                    action="ui.instance.delete",
                    target=normalized,
                )
            message = (
                f"Deleted instance '{normalized}'."
                if deleted
                else f"Instance '{normalized}' not found."
            )
        except (LLMProxyError, ValueError, RuntimeError, OSError) as exc:
            error = _ui_error(exc, "delete_instance")

        ctx = await _ctx()
        ctx.update({"form_values": None, "error": error, "message": message})
        return templates.TemplateResponse(
            request=request,
            name="_nodes_panel.html",
            context=ctx,
        )

    @router.delete("/partials/nodes/{node_name}", response_class=HTMLResponse)
    async def delete_node_partial(request: Request, node_name: str) -> HTMLResponse:
        error: str | None = None
        message: str | None = None
        try:
            deleted = await controller.delete_node(node_name)
            if deleted:
                await db.record_audit_event(
                    actor=actor_from_request(request, settings),
                    action="ui.node.delete",
                    target=node_name,
                )
            message = (
                f"Deleted node '{node_name}'."
                if deleted
                else f"Node '{node_name}' not found."
            )
        except (LLMProxyError, ValueError, RuntimeError, OSError) as exc:
            error = _ui_error(exc, "delete_node")

        ctx = await _ctx()
        ctx.update({"form_values": None, "error": error, "message": message})
        return templates.TemplateResponse(
            request=request,
            name="_nodes_panel.html",
            context=ctx,
        )

    @router.get("/partials/power", response_class=HTMLResponse)
    async def power_partial(request: Request, fresh: int = 0) -> HTMLResponse:
        return await _render_power(request, fresh=bool(fresh))

    @router.post("/partials/power/{node_name}/wake", response_class=HTMLResponse)
    async def wake_power_partial(request: Request, node_name: str) -> HTMLResponse:
        error: str | None = None
        message: str | None = None
        try:
            await controller.start_wake_node(node_name)
            await db.record_audit_event(
                actor=actor_from_request(request, settings),
                action="ui.node.wake",
                target=node_name,
            )
            message = f"Wake-on-LAN started for '{node_name}'. Status will update automatically."
        except (LLMProxyError, ValueError, RuntimeError, OSError) as exc:
            error = _ui_error(exc, "wake_node")
        return await _render_power(request, error=error, message=message, fresh=False)

    @router.post("/partials/power/{node_name}/shutdown", response_class=HTMLResponse)
    async def shutdown_power_partial(
        request: Request,
        node_name: str,
        force: bool = Form(False),
    ) -> HTMLResponse:
        error: str | None = None
        message: str | None = None
        force_shutdown_node: str | None = None
        try:
            await controller.shutdown_node(node_name, force=force)
            await db.record_audit_event(
                actor=actor_from_request(request, settings),
                action="ui.node.force_shutdown" if force else "ui.node.shutdown",
                target=node_name,
            )
            message = f"Shutdown signal sent to '{node_name}'."
        except ActiveLeaseError as exc:
            error = str(exc)
            force_shutdown_node = node_name
        except (LLMProxyError, ValueError, RuntimeError, OSError) as exc:
            error = _ui_error(exc, "shutdown_node")
        return await _render_power(
            request,
            error=error,
            message=message,
            force_shutdown_node=force_shutdown_node,
            fresh=True,
        )

    @router.delete("/partials/power/leases/{lease_id}", response_class=HTMLResponse)
    async def revoke_lease_partial(request: Request, lease_id: UUID) -> HTMLResponse:
        error: str | None = None
        message: str | None = None
        try:
            revoked = await controller.revoke_lease(lease_id)
            if revoked is None:
                error = "Lease already expired or revoked."
            else:
                await db.record_audit_event(
                    actor=actor_from_request(request, settings),
                    action="ui.lease.revoke",
                    target=revoked.node_name,
                    detail=f"owner={revoked.owner}",
                )
                message = f"Revoked lease '{revoked.owner}' on '{revoked.node_name}'."
        except (LLMProxyError, ValueError, RuntimeError, OSError) as exc:
            error = _ui_error(exc, "revoke_lease")
        return await _render_power(request, error=error, message=message)

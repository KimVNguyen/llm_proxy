"""HTMX UI routes for persistent Memory Collections and Lorebook/RAG entries."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from llm_proxy.db import normalize_node_name
from llm_proxy.models import (
    MemoryCollectionNotFoundError,
    MemoryCollectionUpsertRequest,
    MemoryEntryUpsertRequest,
)
from llm_proxy.protocols import DatabaseProtocol
from llm_proxy.security import actor_from_request


async def build_memory_context(
    db: DatabaseProtocol,
    *,
    mount_path: str,
    error: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Assemble Jinja2 template context for the Memory tab."""
    collections = await db.list_memory_collections()
    entries_by_collection = {
        col.collection_name: await db.list_memory_entries(col.collection_name)
        for col in collections
    }
    return {
        "mount_path": mount_path,
        "memory_collections": collections,
        "memory_entries_map": entries_by_collection,
        "memory_error": error,
        "memory_message": message,
    }


def _clean_form_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        if errors:
            return str(errors[0].get("msg", "Invalid input"))
    return str(exc)


def register_memory_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    templates: Jinja2Templates,
    mount_path: str,
) -> None:
    """Register Memory Collection and Entry partial routes on the UI router."""

    async def _render_panel(
        request: Request,
        *,
        error: str | None = None,
        message: str | None = None,
    ) -> HTMLResponse:
        ctx = await build_memory_context(
            db,
            mount_path=mount_path,
            error=error,
            message=message,
        )
        return templates.TemplateResponse(request=request, name="_memory_panel.html", context=ctx)

    @router.get("/partials/memory", response_class=HTMLResponse)
    async def partial_memory(request: Request) -> HTMLResponse:
        return await _render_panel(request)

    @router.post("/partials/memory/collections", response_class=HTMLResponse)
    async def upsert_memory_collection_partial(request: Request) -> HTMLResponse:
        form = await request.form()
        raw_name = str(form.get("collection_name", "")).strip()
        title = str(form.get("title", "")).strip()
        description = str(form.get("description", "")).strip()
        enabled = str(form.get("enabled", "")).lower() in {"on", "true", "1", "yes"}

        try:
            col_name = normalize_node_name(raw_name)
            payload = MemoryCollectionUpsertRequest(
                title=title,
                description=description,
                enabled=enabled,
            )
        except (ValueError, ValidationError) as exc:
            return await _render_panel(request, error=_clean_form_error(exc))

        await db.upsert_memory_collection(col_name, payload)
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="memory.collection.upsert",
            target=col_name,
        )
        return await _render_panel(request, message=f"Saved collection '{col_name}'.")

    @router.post("/partials/memory/collections/{collection_name}/delete", response_class=HTMLResponse)
    async def delete_memory_collection_partial(
        collection_name: str,
        request: Request,
    ) -> HTMLResponse:
        try:
            col_name = normalize_node_name(collection_name)
        except ValueError as exc:
            return await _render_panel(request, error=str(exc))

        deleted = await db.delete_memory_collection(col_name)
        if not deleted:
            return await _render_panel(request, error="Memory collection not found.")
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="memory.collection.delete",
            target=col_name,
        )
        return await _render_panel(request, message=f"Deleted collection '{col_name}'.")

    @router.post(
        "/partials/memory/collections/{collection_name}/entries",
        response_class=HTMLResponse,
    )
    async def upsert_memory_entry_partial(
        collection_name: str,
        request: Request,
    ) -> HTMLResponse:
        form = await request.form()
        title = str(form.get("title", "")).strip()
        content = str(form.get("content", "")).strip()
        raw_keywords = str(form.get("keywords", ""))
        keywords = [k.strip() for k in raw_keywords.split(",") if k.strip()]
        always_include = str(form.get("always_include", "")).lower() in {"on", "true", "1", "yes"}
        try:
            priority = int(str(form.get("priority", "0")).strip() or "0")
        except ValueError:
            priority = 0

        try:
            col_name = normalize_node_name(collection_name)
            payload = MemoryEntryUpsertRequest(
                title=title,
                content=content,
                keywords=keywords,
                always_include=always_include,
                priority=priority,
            )
            saved = await db.upsert_memory_entry(col_name, payload)
        except (ValueError, ValidationError, MemoryCollectionNotFoundError) as exc:
            return await _render_panel(request, error=_clean_form_error(exc))

        await db.record_audit_event(
            actor=actor_from_request(request),
            action="memory.entry.upsert",
            target=f"{col_name}:{saved.id}",
        )
        return await _render_panel(request, message=f"Saved memory entry '{saved.title}'.")

    @router.post(
        "/partials/memory/collections/{collection_name}/entries/{entry_id}/delete",
        response_class=HTMLResponse,
    )
    async def delete_memory_entry_partial(
        collection_name: str,
        entry_id: int,
        request: Request,
    ) -> HTMLResponse:
        try:
            col_name = normalize_node_name(collection_name)
        except ValueError as exc:
            return await _render_panel(request, error=str(exc))

        deleted = await db.delete_memory_entry(col_name, entry_id)
        if not deleted:
            return await _render_panel(request, error="Memory entry not found.")
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="memory.entry.delete",
            target=f"{col_name}:{entry_id}",
        )
        return await _render_panel(request, message="Deleted memory entry.")

"""HTMX UI routes for the Gemini/NotebookLM-style 3-pane Notebooks workspace."""

from contextlib import AsyncExitStack
from typing import Any

import httpx
from fastapi import APIRouter, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from llm_proxy.catalog import build_model_catalog, parse_model_selection
from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.dispatch import acquire_and_prepare_upstream
from llm_proxy.models import (
    LLMProxyError,
    NotebookNoteCreateRequest,
    NotebookNoteType,
    NotebookNotFoundError,
    NotebookUpsertRequest,
    public_error_message,
)
from llm_proxy.net import build_upstream_client
from llm_proxy.notebooks_rag import (
    format_notebook_prompt_block,
    ingest_source_to_notebook,
)
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.security import actor_from_request
from llm_proxy.ui.sidebar import build_sidebar_context

_NOTE_PROMPTS: dict[str, tuple[str, str]] = {
    "summary": (
        "Notebook Summary",
        "Write a concise, structured executive summary of the provided Notebook sources. Cite sources inline as [1], [2], etc.",
    ),
    "faq": (
        "Frequently Asked Questions",
        "Generate 5 key questions and clear answers grounded strictly in the provided Notebook sources. Cite sources inline as [1], [2], etc.",
    ),
    "briefing": (
        "Briefing Doc",
        "Create a briefing document with Key Themes, Important Facts, and Open Questions based strictly on the provided Notebook sources. Cite sources inline as [1], [2], etc.",
    ),
}


def _clean_validation_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        if errors:
            return str(errors[0].get("msg", "Invalid input"))
    return str(exc)


async def build_notebooks_context(
    db: DatabaseProtocol,
    *,
    mount_path: str,
    notebook_id: int | None = None,
    error: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Assemble Jinja2 template context for the 3-pane Notebooks workspace."""
    notebooks = await db.list_notebooks()
    active_nb = None
    if notebook_id is not None:
        active_nb = await db.get_notebook(notebook_id)
    if active_nb is None and notebooks:
        active_nb = notebooks[0]

    sources = await db.list_notebook_sources(active_nb.id) if active_nb else []
    notes = await db.list_notebook_notes(active_nb.id) if active_nb else []
    nb_convs = (
        await db.list_conversations(limit=10, notebook_id=active_nb.id) if active_nb else []
    )
    active_conv = nb_convs[0] if nb_convs else None
    nb_messages = await db.list_chat_messages(active_conv.id) if active_conv else []
    instances = await db.list_instances()
    catalog = build_model_catalog(instances, disambiguate_duplicates=True)
    model_options = [{"id": entry.option_id, "label": entry.label} for entry in catalog]
    sidebar_ctx = await build_sidebar_context(db, active_notebook=active_nb)

    return {
        "mount_path": mount_path,
        "active_tab": "notebooks",
        **sidebar_ctx,
        "notebook_sources": sources,
        "notebook_notes": notes,
        "active_conversation": active_conv,
        "messages": nb_messages,
        "model_options": model_options,
        "notebook_error": error,
        "notebook_message": message,
        "oob": False,
    }


def register_notebooks_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    settings: Settings,
    templates: Jinja2Templates,
    mount_path: str,
) -> None:
    """Register Notebooks workspace, Sources, and Studio/Notes HTMX partial routes."""

    async def _render_panel(
        request: Request,
        *,
        notebook_id: int | None = None,
        error: str | None = None,
        message: str | None = None,
        oob: bool = True,
        push_url: str | None = None,
    ) -> HTMLResponse:
        ctx = await build_notebooks_context(
            db,
            mount_path=mount_path,
            notebook_id=notebook_id,
            error=error,
            message=message,
        )
        ctx["oob"] = oob
        resp = templates.TemplateResponse(request=request, name="_notebooks_panel.html", context=ctx)
        if push_url:
            resp.headers["HX-Push-Url"] = push_url
        return resp

    @router.get("/partials/notebooks", response_class=HTMLResponse)
    async def partial_notebooks(request: Request, notebook_id: int | None = None) -> HTMLResponse:
        return await _render_panel(request, notebook_id=notebook_id, oob=True)

    @router.post("/partials/notebooks/new", response_class=HTMLResponse)
    async def new_notebook_partial(request: Request) -> HTMLResponse:
        saved = await db.create_notebook(NotebookUpsertRequest(title="New Notebook"))
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.upsert",
            target=str(saved.id),
        )
        return await _render_panel(
            request,
            notebook_id=saved.id,
            oob=True,
            push_url=f"{mount_path}/?tab=notebooks&notebook_id={saved.id}",
        )

    @router.post("/partials/notebooks", response_class=HTMLResponse)
    async def create_notebook_partial(request: Request) -> HTMLResponse:
        form = await request.form()
        title = str(form.get("title", "")).strip()
        description = str(form.get("description", "")).strip()
        try:
            payload = NotebookUpsertRequest(title=title, description=description)
        except (ValueError, ValidationError) as exc:
            return await _render_panel(request, error=_clean_validation_error(exc))

        saved = await db.create_notebook(payload)
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.upsert",
            target=str(saved.id),
        )
        return await _render_panel(
            request,
            notebook_id=saved.id,
            message=f"Created notebook '{saved.title}'.",
            oob=True,
            push_url=f"{mount_path}/?tab=notebooks&notebook_id={saved.id}",
        )

    @router.post("/partials/notebooks/{notebook_id}/rename", response_class=HTMLResponse)
    async def rename_notebook_partial(
        request: Request,
        notebook_id: int,
        title: str = Form(""),
    ) -> HTMLResponse:
        existing = await db.get_notebook(notebook_id)
        if existing is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found")
        cleaned_title = title.strip()[:120]
        updated = existing
        if cleaned_title:
            maybe = await db.update_notebook(
                notebook_id,
                NotebookUpsertRequest(title=cleaned_title, description=existing.description),
            )
            if maybe is not None:
                updated = maybe
        sidebar_ctx = await build_sidebar_context(db, active_notebook=updated)
        return templates.TemplateResponse(
            request=request,
            name="_sidebar_chats.html",
            context={
                "mount_path": mount_path,
                "active_tab": "notebooks",
                **sidebar_ctx,
                "oob": False,
            },
        )

    @router.post("/partials/notebooks/{notebook_id}/delete", response_class=HTMLResponse)
    async def delete_notebook_partial(notebook_id: int, request: Request) -> HTMLResponse:
        deleted = await db.delete_notebook(notebook_id)
        if not deleted:
            return await _render_panel(request, error="Notebook not found.")
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.delete",
            target=str(notebook_id),
        )
        remaining = await db.list_notebooks()
        next_url = (
            f"{mount_path}/?tab=notebooks&notebook_id={remaining[0].id}"
            if remaining
            else f"{mount_path}/?tab=notebooks"
        )
        return await _render_panel(
            request,
            message="Deleted notebook.",
            oob=True,
            push_url=next_url,
        )

    @router.post("/partials/notebooks/{notebook_id}/sources", response_class=HTMLResponse)
    async def add_notebook_source_partial(notebook_id: int, request: Request) -> HTMLResponse:
        form = await request.form()
        title = str(form.get("title", "")).strip()
        pasted = str(form.get("document_text", "")).strip()
        upload = form.get("file")

        try:
            if isinstance(upload, UploadFile) and (upload.filename or "").strip():
                raw_bytes = await upload.read(5 * 1024 * 1024 + 1)
                filename = upload.filename or ""
            else:
                raw_bytes = pasted.encode("utf-8")
                filename = ""
            saved = await ingest_source_to_notebook(
                db,
                notebook_id,
                title=title,
                raw_bytes=raw_bytes,
                filename=filename,
            )
        except (ValueError, NotebookNotFoundError) as exc:
            return await _render_panel(request, notebook_id=notebook_id, error=str(exc))

        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.source.upload",
            target=f"{notebook_id}:{saved.id}",
            detail=f"chunks={saved.chunk_count}",
        )
        return await _render_panel(
            request,
            notebook_id=notebook_id,
            message=f"Added source '{saved.title}' ({saved.chunk_count} chunks).",
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/sources/{source_id}/toggle",
        response_class=HTMLResponse,
    )
    async def toggle_notebook_source_partial(
        notebook_id: int,
        source_id: int,
        request: Request,
    ) -> HTMLResponse:
        sources = await db.list_notebook_sources(notebook_id)
        current = next((s for s in sources if s.id == source_id), None)
        if current is None:
            return await _render_panel(
                request, notebook_id=notebook_id, error="Source not found."
            )
        await db.set_notebook_source_enabled(notebook_id, source_id, not current.enabled)
        return await _render_panel(request, notebook_id=notebook_id)

    @router.post(
        "/partials/notebooks/{notebook_id}/sources/{source_id}/delete",
        response_class=HTMLResponse,
    )
    async def delete_notebook_source_partial(
        notebook_id: int,
        source_id: int,
        request: Request,
    ) -> HTMLResponse:
        deleted = await db.delete_notebook_source(notebook_id, source_id)
        if not deleted:
            return await _render_panel(
                request, notebook_id=notebook_id, error="Source not found."
            )
        return await _render_panel(
            request, notebook_id=notebook_id, message="Removed source."
        )

    @router.post("/partials/notebooks/{notebook_id}/notes", response_class=HTMLResponse)
    async def create_notebook_note_partial(notebook_id: int, request: Request) -> HTMLResponse:
        form = await request.form()
        title = str(form.get("title", "")).strip() or "Pinned Note"
        content = str(form.get("content", "")).strip()
        try:
            payload = NotebookNoteCreateRequest(title=title, content=content, note_type="note")
            saved = await db.add_notebook_note(notebook_id, payload)
        except (ValueError, ValidationError, NotebookNotFoundError) as exc:
            return await _render_panel(
                request, notebook_id=notebook_id, error=_clean_validation_error(exc)
            )
        return await _render_panel(
            request, notebook_id=notebook_id, message=f"Saved note '{saved.title}'."
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/notes/generate",
        response_class=HTMLResponse,
    )
    async def generate_notebook_note_partial(notebook_id: int, request: Request) -> HTMLResponse:
        form = await request.form()
        raw_type = str(form.get("note_type", "summary")).strip().lower()
        model = str(form.get("model", "")).strip()
        if raw_type not in _NOTE_PROMPTS:
            raw_type = "summary"
        note_type: NotebookNoteType = raw_type  # type: ignore[assignment]
        note_title, instruction = _NOTE_PROMPTS[raw_type]

        sources = [s for s in await db.list_notebook_sources(notebook_id) if s.enabled]
        if not sources:
            return await _render_panel(
                request,
                notebook_id=notebook_id,
                error="Enable at least one source before generating a briefing.",
            )
        chunks = await db.list_notebook_chunks(notebook_id)
        enabled_ids = {s.id for s in sources}
        active_chunks = [c for c in chunks if c.source_id in enabled_ids][:12]
        prompt_block, _meta = format_notebook_prompt_block(active_chunks)

        app_state = request.app.state
        selector = getattr(app_state, "node_selector", None) or NodeSelector(db)
        app_http: httpx.AsyncClient | None = getattr(app_state, "http_client", None)
        client = (
            app_http
            if app_http is not None
            else build_upstream_client(settings, timeout=httpx.Timeout(120.0, connect=10.0))
        )
        stack = AsyncExitStack()
        try:
            selected_instance, chosen_model = parse_model_selection(model)
            node, instance = await selector.select_target(
                requested_instance=selected_instance,
                model=chosen_model or None,
            )
            prepared = await acquire_and_prepare_upstream(
                stack,
                db=db,
                power_manager=power_manager,
                node=node,
                instance=instance,
                path="/v1/chat/completions",
                model=chosen_model,
                lease_owner="ui-notebook-studio",
                app_state=app_state,
                use_memory_queue=True,
            )
            target = prepared.target
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if target.auth_header:
                headers["Authorization"] = target.auth_header
            payload: dict[str, Any] = {
                "messages": [
                    {"role": "system", "content": prompt_block},
                    {"role": "user", "content": instruction},
                ],
                "stream": False,
                "temperature": 0.3,
            }
            if target.upstream_model:
                payload["model"] = target.upstream_model
            resp = await client.post(target.target_url, headers=headers, json=payload)
            if resp.status_code >= 400:
                return await _render_panel(
                    request,
                    notebook_id=notebook_id,
                    error=f"Upstream returned HTTP {resp.status_code}.",
                )
            data = resp.json()
            choices = data.get("choices", []) if isinstance(data, dict) else []
            msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
            generated_text = str(msg.get("content", "")).strip()
            if not generated_text:
                return await _render_panel(
                    request, notebook_id=notebook_id, error="Model returned an empty briefing."
                )
            await db.add_notebook_note(
                notebook_id,
                NotebookNoteCreateRequest(
                    title=note_title,
                    content=generated_text,
                    note_type=note_type,
                ),
            )
            return await _render_panel(
                request, notebook_id=notebook_id, message=f"Generated {note_title}."
            )
        except (httpx.HTTPError, LLMProxyError, ValueError, RuntimeError, OSError) as exc:
            return await _render_panel(
                request,
                notebook_id=notebook_id,
                error=public_error_message(exc, fallback="Failed to generate notebook note."),
            )
        finally:
            await stack.aclose()
            if app_http is None:
                await client.aclose()

    @router.post(
        "/partials/notebooks/{notebook_id}/notes/{note_id}/delete",
        response_class=HTMLResponse,
    )
    async def delete_notebook_note_partial(
        notebook_id: int,
        note_id: int,
        request: Request,
    ) -> HTMLResponse:
        deleted = await db.delete_notebook_note(notebook_id, note_id)
        if not deleted:
            return await _render_panel(
                request, notebook_id=notebook_id, error="Note not found."
            )
        return await _render_panel(
            request, notebook_id=notebook_id, message="Deleted note."
        )

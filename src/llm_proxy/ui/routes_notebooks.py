"""HTMX UI routes for the Gemini/NotebookLM-style 3-pane Notebooks workspace."""

import asyncio
from contextlib import AsyncExitStack
from typing import Any

import httpx
from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile

from llm_proxy.catalog import build_model_catalog, parse_model_selection
from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.dispatch import acquire_and_prepare_upstream
from llm_proxy.models import (
    ConversationNotFoundError,
    LLMProxyError,
    NotebookNoteCreateRequest,
    NotebookNoteType,
    NotebookNotFoundError,
    NotebookUpsertRequest,
    public_error_message,
)
from llm_proxy.net import build_upstream_client
from llm_proxy.notebooks_rag import (
    SourceConflictError,
    ingest_source_to_notebook,
    maybe_enqueue_notebook_index,
    resolve_editor_language,
    save_conversation_as_notebook_source,
    save_notebook_source_and_reindex,
    select_notebook_studio_context,
)
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.security import actor_from_request
from llm_proxy.ui.routes_chat import build_chat_context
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
    conversation_id: int | None = None,
    view: str = "chat",
    error: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Assemble Jinja2 template context for the Notebooks workspace."""
    resolved_view = view if view in {"chat", "sources", "notes"} else "chat"
    if notebook_id is not None:
        notebooks, active_nb, instances = await asyncio.gather(
            db.list_notebooks(),
            db.get_notebook(notebook_id),
            db.list_instances(),
        )
    else:
        notebooks, instances = await asyncio.gather(
            db.list_notebooks(),
            db.list_instances(),
        )
        active_nb = None
    if active_nb is None and notebooks:
        active_nb = notebooks[0]

    if active_nb is not None:
        sources, notes, nb_convs, fetched_conv = await asyncio.gather(
            db.list_notebook_sources(active_nb.id),
            db.list_notebook_notes(active_nb.id),
            db.list_conversations(limit=50, notebook_id=active_nb.id),
            db.get_conversation(conversation_id)
            if conversation_id is not None
            else asyncio.sleep(0, result=None),
        )
    else:
        sources, notes, nb_convs, fetched_conv = [], [], [], None

    active_conv = None
    if active_nb is not None and conversation_id is not None:
        active_conv = next((c for c in nb_convs if c.id == conversation_id), None)
        if (
            active_conv is None
            and fetched_conv is not None
            and fetched_conv.notebook_id == active_nb.id
        ):
            active_conv = fetched_conv
            nb_convs = [fetched_conv, *nb_convs]
    if active_conv is None and nb_convs:
        active_conv = nb_convs[0]

    nb_messages, sidebar_ctx = await asyncio.gather(
        db.list_chat_messages(active_conv.id)
        if active_conv
        else asyncio.sleep(0, result=[]),
        build_sidebar_context(
            db,
            active_notebook=active_nb,
            active_conversation=active_conv,
            notebook_conversations=nb_convs,
            notebook_sources=sources,
            notebook_notes=notes,
            all_notebooks=notebooks,
        ),
    )
    catalog = build_model_catalog(instances, disambiguate_duplicates=True)
    model_options = [{"id": entry.option_id, "label": entry.label} for entry in catalog]

    return {
        "mount_path": mount_path,
        "active_tab": "notebooks",
        **sidebar_ctx,
        "notebook_sources": sources,
        "notebook_notes": notes,
        "notebook_conversations": nb_convs,
        "notebook_view": resolved_view,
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
        conversation_id: int | None = None,
        view: str = "chat",
        error: str | None = None,
        message: str | None = None,
        oob: bool = True,
        push_url: str | None = None,
    ) -> HTMLResponse:
        ctx = await build_notebooks_context(
            db,
            mount_path=mount_path,
            notebook_id=notebook_id,
            conversation_id=conversation_id,
            view=view,
            error=error,
            message=message,
        )
        ctx["oob"] = oob
        resp = templates.TemplateResponse(
            request=request, name="_notebooks_panel.html", context=ctx
        )
        if push_url:
            resp.headers["HX-Push-Url"] = push_url
        return resp

    async def _render_right_sidebar(
        request: Request,
        *,
        notebook_id: int,
        view: str = "sources",
        error: str | None = None,
        message: str | None = None,
    ) -> HTMLResponse:
        """Render only #notebook-right-sidebar so chat state stays intact across Sources/Notes actions."""
        resolved_tab = view if view in {"sources", "notes"} else "sources"
        active_nb, sources, notes = await asyncio.gather(
            db.get_notebook(notebook_id),
            db.list_notebook_sources(notebook_id),
            db.list_notebook_notes(notebook_id),
        )
        if active_nb is None:
            return await _render_panel(request, error=error or "Notebook not found.")
        sidebar_ctx = await build_sidebar_context(
            db,
            active_notebook=active_nb,
            notebook_sources=sources,
            notebook_notes=notes,
        )
        return templates.TemplateResponse(
            request=request,
            name="_notebook_right_sidebar.html",
            context={
                "mount_path": mount_path,
                "active_tab": "notebooks",
                **sidebar_ctx,
                "active_notebook": active_nb,
                "notebook_sources": sources,
                "notebook_notes": notes,
                "right_open": True,
                "right_tab": resolved_tab,
                "notebook_error": error,
                "notebook_message": message,
                "oob_sidebar": True,
                "oob": True,
            },
        )

    @router.get("/partials/notebooks", response_class=HTMLResponse)
    async def partial_notebooks(
        request: Request,
        notebook_id: int | None = None,
        conversation_id: int | None = None,
        view: str = "chat",
    ) -> HTMLResponse:
        resolved_view = view if view in {"chat", "sources", "notes"} else "chat"
        push_url: str | None = None
        if notebook_id is not None:
            push_url = f"{mount_path}/?tab=notebooks&notebook_id={notebook_id}"
            if resolved_view != "chat":
                push_url += f"&view={resolved_view}"
            elif conversation_id is not None:
                push_url += f"&conversation_id={conversation_id}"
        return await _render_panel(
            request,
            notebook_id=notebook_id,
            conversation_id=conversation_id,
            view=resolved_view,
            oob=True,
            push_url=push_url,
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/chats/new", response_class=HTMLResponse
    )
    async def new_notebook_chat_partial(
        notebook_id: int, request: Request
    ) -> HTMLResponse:
        """Create a new blank conversation scoped inside the given Notebook."""
        nb = await db.get_notebook(notebook_id)
        if nb is None:
            return await _render_panel(request, error="Notebook not found.")
        conv = await db.create_conversation(title="New Chat", notebook_id=notebook_id)
        return await _render_panel(
            request,
            notebook_id=notebook_id,
            conversation_id=conv.id,
            oob=True,
            push_url=f"{mount_path}/?tab=notebooks&notebook_id={notebook_id}&conversation_id={conv.id}",
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/chats/{conversation_id}/attach",
        response_class=HTMLResponse,
    )
    async def attach_chat_to_notebook_partial(
        notebook_id: int,
        conversation_id: int,
        request: Request,
    ) -> HTMLResponse:
        """Attach an existing standalone conversation into a Notebook workspace."""
        try:
            updated = await db.set_conversation_notebook(conversation_id, notebook_id)
        except NotebookNotFoundError:
            return await _render_panel(request, error="Notebook not found.")
        if updated is None:
            return await _render_panel(
                request, notebook_id=notebook_id, error="Conversation not found."
            )
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.chat.assign",
            target=f"{notebook_id}:{conversation_id}",
        )
        return await _render_panel(
            request,
            notebook_id=notebook_id,
            conversation_id=conversation_id,
            message=f"Moved chat '{updated.title}' into notebook.",
            oob=True,
            push_url=f"{mount_path}/?tab=notebooks&notebook_id={notebook_id}&conversation_id={conversation_id}",
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/chats/{conversation_id}/detach",
        response_class=HTMLResponse,
    )
    async def detach_chat_from_notebook_partial(
        notebook_id: int,
        conversation_id: int,
        request: Request,
    ) -> HTMLResponse:
        """Detach a conversation from a Notebook and switch back to the Chat view."""
        existing = await db.get_conversation(conversation_id)
        if existing is None or existing.notebook_id != notebook_id:
            return await _render_panel(
                request,
                notebook_id=notebook_id,
                error="Conversation not found in this notebook.",
            )
        await db.set_conversation_notebook(conversation_id, None)
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.chat.detach",
            target=f"{notebook_id}:{conversation_id}",
        )
        ctx = await build_chat_context(
            db,
            conversation_id,
            mount_path=mount_path,
            status_cache=getattr(request.app.state, "status_cache", None),
            settings=settings,
        )
        ctx["oob"] = True
        resp = templates.TemplateResponse(
            request=request, name="_chat_panel.html", context=ctx
        )
        resp.headers["HX-Push-Url"] = (
            f"{mount_path}/?tab=chat&conversation_id={conversation_id}"
        )
        return resp

    @router.post(
        "/partials/notebooks/{notebook_id}/chats/{conversation_id}/delete",
        response_class=HTMLResponse,
    )
    async def delete_notebook_chat_partial(
        notebook_id: int,
        conversation_id: int,
        request: Request,
    ) -> HTMLResponse:
        """Permanently delete a conversation belonging to a Notebook."""
        existing = await db.get_conversation(conversation_id)
        if existing is None or existing.notebook_id != notebook_id:
            return await _render_panel(
                request,
                notebook_id=notebook_id,
                error="Conversation not found in this notebook.",
            )
        await db.delete_conversation(conversation_id)
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.chat.delete",
            target=f"{notebook_id}:{conversation_id}",
        )
        remaining = await db.list_conversations(limit=1, notebook_id=notebook_id)
        next_conv_id = remaining[0].id if remaining else None
        push_url = f"{mount_path}/?tab=notebooks&notebook_id={notebook_id}"
        if next_conv_id is not None:
            push_url = f"{push_url}&conversation_id={next_conv_id}"
        return await _render_panel(
            request,
            notebook_id=notebook_id,
            conversation_id=next_conv_id,
            view="chat",
            message=f"Deleted chat '{existing.title}'.",
            oob=True,
            push_url=push_url,
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/sources/from-chat/{conversation_id}",
        response_class=HTMLResponse,
    )
    async def save_chat_as_notebook_source_partial(
        notebook_id: int,
        conversation_id: int,
        request: Request,
    ) -> HTMLResponse:
        """Snapshot a conversation transcript as a searchable Markdown source inside a Notebook."""
        try:
            conv, saved = await save_conversation_as_notebook_source(
                db,
                notebook_id=notebook_id,
                conversation_id=conversation_id,
            )
        except (NotebookNotFoundError, ConversationNotFoundError, ValueError) as exc:
            return await _render_panel(
                request,
                notebook_id=notebook_id,
                error=public_error_message(
                    exc, fallback="Could not save chat as source."
                ),
            )
        await maybe_enqueue_notebook_index(
            request.app.state,
            db,
            settings,
            notebook_id=notebook_id,
            source_id=saved.id,
        )
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.source.from_chat",
            target=f"{notebook_id}:{saved.id}",
            detail=f"conversation_id={conversation_id},chunks={saved.chunk_count}",
        )
        return await _render_panel(
            request,
            notebook_id=notebook_id,
            view="sources",
            message=f"Saved chat '{conv.title}' as source ({saved.chunk_count} chunks).",
            oob=True,
            push_url=f"{mount_path}/?tab=notebooks&notebook_id={notebook_id}",
        )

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

    @router.post(
        "/partials/notebooks/{notebook_id}/rename", response_class=HTMLResponse
    )
    async def rename_notebook_partial(
        request: Request,
        notebook_id: int,
        title: str = Form(""),
    ) -> HTMLResponse:
        existing = await db.get_notebook(notebook_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found"
            )
        cleaned_title = title.strip()[:120]
        updated = existing
        if cleaned_title:
            maybe = await db.update_notebook(
                notebook_id,
                NotebookUpsertRequest(
                    title=cleaned_title, description=existing.description
                ),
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

    @router.post(
        "/partials/notebooks/{notebook_id}/delete", response_class=HTMLResponse
    )
    async def delete_notebook_partial(
        notebook_id: int, request: Request
    ) -> HTMLResponse:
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

    @router.post(
        "/partials/notebooks/{notebook_id}/sources", response_class=HTMLResponse
    )
    async def add_notebook_source_partial(
        notebook_id: int, request: Request
    ) -> HTMLResponse:
        form = await request.form()
        title = str(form.get("title", "")).strip()
        pasted = str(form.get("document_text", "")).strip()
        upload = form.get("file")

        try:
            if (
                isinstance(upload, StarletteUploadFile)
                and (upload.filename or "").strip()
            ):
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
            return await _render_right_sidebar(
                request, notebook_id=notebook_id, view="sources", error=str(exc)
            )

        await maybe_enqueue_notebook_index(
            request.app.state,
            db,
            settings,
            notebook_id=notebook_id,
            source_id=saved.id,
        )
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.source.upload",
            target=f"{notebook_id}:{saved.id}",
            detail=f"chunks={saved.chunk_count}",
        )
        return await _render_right_sidebar(
            request,
            notebook_id=notebook_id,
            view="sources",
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
        current = await db.get_notebook_source(notebook_id, source_id)
        if current is None:
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="sources",
                error="Source not found.",
            )
        await db.set_notebook_source_enabled(
            notebook_id, source_id, not current.enabled
        )
        return await _render_right_sidebar(
            request, notebook_id=notebook_id, view="sources"
        )

    @router.get(
        "/partials/notebooks/{notebook_id}/sources/{source_id}",
        response_class=HTMLResponse,
    )
    async def view_notebook_source_partial(
        notebook_id: int,
        source_id: int,
        request: Request,
    ) -> HTMLResponse:
        """Render extracted text and indexed chunks for a Notebook source."""
        source = await db.get_notebook_source(notebook_id, source_id)
        if source is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Source not found"
            )
        chunks = await db.list_notebook_chunks(notebook_id, source_id=source_id)
        count_fn = getattr(db, "count_notebook_source_embeddings", None)
        if count_fn is not None:
            total_chunks, embedded_count = await count_fn(notebook_id, source_id)
        else:
            total_chunks = len(chunks)
            embedded_count = sum(1 for ch in chunks if ch.embedding)
        return templates.TemplateResponse(
            request=request,
            name="_notebook_source_viewer.html",
            context={
                "mount_path": mount_path,
                "source": source,
                "chunks": chunks,
                "total_chunks": total_chunks,
                "embedded_count": embedded_count,
            },
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/sources/{source_id}/edit",
        response_class=HTMLResponse,
    )
    async def edit_notebook_source_partial(
        notebook_id: int,
        source_id: int,
        request: Request,
    ) -> HTMLResponse:
        """Update a Notebook source's title and content, re-chunk, and re-index."""
        form = await request.form()
        title = str(form.get("title", "")).strip()
        content = str(form.get("content", "")).strip()
        expected_sha256 = str(form.get("expected_sha256", "")).strip() or None
        try:
            result = await save_notebook_source_and_reindex(
                db=db,
                app_state=request.app.state,
                settings=settings,
                notebook_id=notebook_id,
                source_id=source_id,
                title=title,
                content=content,
                expected_sha256=expected_sha256,
                actor=actor_from_request(request),
            )
        except (ValueError, SourceConflictError) as exc:
            return await _render_right_sidebar(
                request, notebook_id=notebook_id, view="sources", error=str(exc)
            )
        if result is None:
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="sources",
                error="Source not found.",
            )
        updated = result.source
        return await _render_right_sidebar(
            request,
            notebook_id=notebook_id,
            view="sources",
            message=f"Updated source '{updated.title}' ({updated.chunk_count} chunks).",
        )

    @router.get("/notebooks/{notebook_id}/sources/{source_id}/json")
    async def get_notebook_source_json(
        notebook_id: int,
        source_id: int,
    ) -> JSONResponse:
        """Return structured Notebook source content, language, SHA-256, and chunks for Monaco."""
        source = await db.get_notebook_source(notebook_id, source_id)
        if source is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Source not found"
            )
        chunks = await db.list_notebook_chunks(notebook_id, source_id=source_id)
        return JSONResponse(
            {
                "id": source.id,
                "notebook_id": source.notebook_id,
                "title": source.title,
                "content": source.content,
                "source_type": source.source_type,
                "language": resolve_editor_language(source.source_type),
                "content_sha256": source.content_sha256,
                "chunking_mode": source.chunking_mode,
                "indexing_status": source.indexing_status,
                "token_count": source.token_count,
                "chunk_count": source.chunk_count,
                "enabled": source.enabled,
                "chunks": [
                    {
                        "chunk_index": ch.chunk_index,
                        "title": ch.title,
                        "heading_path": ch.heading_path,
                        "context_summary": ch.context_summary,
                        "token_count": ch.token_count,
                        "start_char": ch.start_char,
                        "end_char": ch.end_char,
                    }
                    for ch in chunks
                ],
            }
        )

    @router.post("/notebooks/{notebook_id}/sources/{source_id}/save")
    async def save_notebook_source_json(
        notebook_id: int,
        source_id: int,
        request: Request,
    ) -> JSONResponse:
        """Save source edits from Monaco with optimistic SHA-256 conflict detection."""
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            raw_body = await request.json()
            if not isinstance(raw_body, dict):
                return JSONResponse(
                    {"detail": "Invalid JSON payload."},
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                )
            title = str(raw_body.get("title", "")).strip() or None
            content = (
                str(raw_body["content"])
                if raw_body.get("content") is not None
                else None
            )
            expected_sha256 = (
                str(raw_body.get("expected_sha256", "") or "").strip() or None
            )
        else:
            form = await request.form()
            title = str(form.get("title", "")).strip() or None
            content_raw = form.get("content")
            content = str(content_raw) if content_raw is not None else None
            expected_sha256 = str(form.get("expected_sha256", "") or "").strip() or None

        try:
            result = await save_notebook_source_and_reindex(
                db=db,
                app_state=request.app.state,
                settings=settings,
                notebook_id=notebook_id,
                source_id=source_id,
                title=title,
                content=content,
                expected_sha256=expected_sha256,
                actor=actor_from_request(request),
            )
        except SourceConflictError as exc:
            cur = exc.current_source
            return JSONResponse(
                {
                    "detail": str(exc),
                    "current_source": {
                        "id": cur.id,
                        "title": cur.title,
                        "content": cur.content,
                        "content_sha256": cur.content_sha256,
                        "language": resolve_editor_language(cur.source_type),
                    },
                },
                status_code=status.HTTP_409_CONFLICT,
            )
        except ValueError as exc:
            return JSONResponse(
                {"detail": str(exc)},
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )

        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Source not found"
            )
        updated = result.source
        return JSONResponse(
            {
                "id": updated.id,
                "notebook_id": updated.notebook_id,
                "title": updated.title,
                "source_type": updated.source_type,
                "language": resolve_editor_language(updated.source_type),
                "content_sha256": updated.content_sha256,
                "indexing_status": updated.indexing_status,
                "token_count": updated.token_count,
                "chunk_count": updated.chunk_count,
                "content_changed": result.content_changed,
                "reindexed": result.reindexed,
            }
        )

    @router.post("/notebooks/{notebook_id}/sources/quick")
    async def quick_create_notebook_source_json(
        notebook_id: int,
        request: Request,
    ) -> JSONResponse:
        """Create a blank Markdown source in one click and return JSON for immediate Monaco editing."""
        nb = await db.get_notebook(notebook_id)
        if nb is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found"
            )
        ctype = (request.headers.get("content-type") or "").lower()
        title = "untitled.md"
        if "application/json" in ctype:
            raw_body = await request.json()
            if isinstance(raw_body, dict) and raw_body.get("title"):
                title = str(raw_body["title"]).strip() or "untitled.md"
        heading = title.rsplit(".", 1)[0] if "." in title else title
        initial_content = f"# {heading}\n\n"
        try:
            source = await ingest_source_to_notebook(
                db,
                notebook_id,
                title=title,
                raw_bytes=initial_content.encode("utf-8"),
                filename=title,
            )
        except (ValueError, NotebookNotFoundError, LLMProxyError) as exc:
            return JSONResponse(
                {"detail": _clean_validation_error(exc)},
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        await maybe_enqueue_notebook_index(
            request.app.state,
            db,
            settings,
            notebook_id=notebook_id,
            source_id=source.id,
        )
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.source.quick_create",
            target=f"{notebook_id}:{source.id}",
            detail=f"chunks={source.chunk_count}",
        )
        return JSONResponse(
            {
                "id": source.id,
                "notebook_id": source.notebook_id,
                "title": source.title,
                "source_type": source.source_type,
                "language": resolve_editor_language(source.source_type),
                "content": source.content,
                "content_sha256": source.content_sha256,
            }
        )

    @router.post("/notebooks/{notebook_id}/notes/quick")
    async def quick_create_notebook_note_json(
        notebook_id: int,
        request: Request,
    ) -> JSONResponse:
        """Create a Markdown note in one click and return JSON for immediate Monaco editing."""
        nb = await db.get_notebook(notebook_id)
        if nb is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found"
            )
        ctype = (request.headers.get("content-type") or "").lower()
        title = "Untitled Note"
        custom_content: str | None = None
        if "application/json" in ctype:
            raw_body = await request.json()
            if isinstance(raw_body, dict):
                if raw_body.get("title"):
                    title = str(raw_body["title"]).strip()[:120] or "Untitled Note"
                if raw_body.get("content") is not None:
                    custom_content = str(raw_body["content"]).strip()
        initial_content = custom_content or f"# {title}\n\n"
        try:
            saved = await db.add_notebook_note(
                notebook_id,
                NotebookNoteCreateRequest(
                    title=title,
                    content=initial_content,
                    note_type="note",
                ),
            )
        except (ValueError, ValidationError, NotebookNotFoundError) as exc:
            return JSONResponse(
                {"detail": _clean_validation_error(exc)},
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.note.quick_create",
            target=f"{notebook_id}:{saved.id}",
        )
        return JSONResponse(
            {
                "id": saved.id,
                "notebook_id": saved.notebook_id,
                "title": saved.title,
                "note_type": saved.note_type,
                "content": saved.content,
            }
        )

    @router.post("/notebooks/{notebook_id}/notes/{note_id}/save")
    async def save_notebook_note_json(
        notebook_id: int,
        note_id: int,
        request: Request,
    ) -> JSONResponse:
        """Save Note edits from Monaco directly to the database."""
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            raw_body = await request.json()
            if not isinstance(raw_body, dict):
                return JSONResponse(
                    {"detail": "Invalid JSON payload."},
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                )
            title = str(raw_body.get("title", "")).strip() or None
            content_raw = raw_body.get("content")
            content = str(content_raw) if content_raw is not None else None
        else:
            form = await request.form()
            title = str(form.get("title", "")).strip() or None
            content_raw = form.get("content")
            content = str(content_raw) if content_raw is not None else None

        if content is not None and not content.strip():
            return JSONResponse(
                {"detail": "Note content cannot be empty."},
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        updated = await db.update_notebook_note(
            notebook_id,
            note_id,
            title=title,
            content=content,
        )
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Note not found"
            )
        return JSONResponse(
            {
                "id": updated.id,
                "notebook_id": updated.notebook_id,
                "title": updated.title,
                "note_type": updated.note_type,
                "content": updated.content,
            }
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/sources/{source_id}/reindex",
        response_class=HTMLResponse,
    )
    async def reindex_notebook_source_partial(
        notebook_id: int,
        source_id: int,
        request: Request,
    ) -> HTMLResponse:
        """Enqueue background LLM logical chunking for a Notebook source."""
        existing = await db.get_notebook_source(notebook_id, source_id)
        if existing is None:
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="sources",
                error="Source not found.",
            )
        enqueued = await maybe_enqueue_notebook_index(
            request.app.state,
            db,
            settings,
            notebook_id=notebook_id,
            source_id=source_id,
            force=True,
        )
        if request.query_params.get("viewer") == "1":
            return await view_notebook_source_partial(notebook_id, source_id, request)
        msg = (
            f"Queued smart indexing for '{existing.title}'."
            if enqueued
            else "Background indexing worker is not configured."
        )
        return await _render_right_sidebar(
            request,
            notebook_id=notebook_id,
            view="sources",
            message=msg if enqueued else None,
            error=None if enqueued else msg,
        )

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
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="sources",
                error="Source not found.",
            )
        return await _render_right_sidebar(
            request, notebook_id=notebook_id, view="sources", message="Removed source."
        )

    @router.post("/partials/notebooks/{notebook_id}/notes", response_class=HTMLResponse)
    async def create_notebook_note_partial(
        notebook_id: int, request: Request
    ) -> HTMLResponse:
        form = await request.form()
        title = str(form.get("title", "")).strip() or "Pinned Note"
        content = str(form.get("content", "")).strip()
        try:
            payload = NotebookNoteCreateRequest(
                title=title, content=content, note_type="note"
            )
            saved = await db.add_notebook_note(notebook_id, payload)
        except (ValueError, ValidationError, NotebookNotFoundError) as exc:
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error=_clean_validation_error(exc),
            )
        return await _render_right_sidebar(
            request,
            notebook_id=notebook_id,
            view="notes",
            message=f"Saved note '{saved.title}'.",
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/notes/generate",
        response_class=HTMLResponse,
    )
    async def generate_notebook_note_partial(
        notebook_id: int, request: Request
    ) -> HTMLResponse:
        form = await request.form()
        raw_type = str(form.get("note_type", "summary")).strip().lower()
        model = str(form.get("model", "")).strip()
        if raw_type not in _NOTE_PROMPTS:
            raw_type = "summary"
        note_type: NotebookNoteType = raw_type  # type: ignore[assignment]
        note_title, instruction = _NOTE_PROMPTS[raw_type]

        sources = [s for s in await db.list_notebook_sources(notebook_id) if s.enabled]
        if not sources:
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error="Enable at least one source before generating a briefing.",
            )

        app_state = request.app.state
        selector = getattr(app_state, "node_selector", None) or NodeSelector(db)
        app_http: httpx.AsyncClient | None = getattr(app_state, "http_client", None)
        client = (
            app_http
            if app_http is not None
            else build_upstream_client(
                settings, timeout=httpx.Timeout(120.0, connect=10.0)
            )
        )
        stack = AsyncExitStack()
        try:
            selected_instance, chosen_model = parse_model_selection(model)
            node, instance = await selector.select_target(
                requested_instance=selected_instance,
                model=chosen_model or None,
            )
            context_length = (
                instance.model_context_lengths.get(chosen_model, 8192)
                if instance is not None and chosen_model
                else 8192
            )
            prompt_block, _meta = await select_notebook_studio_context(
                db=db,
                notebook_id=notebook_id,
                context_length=context_length,
                settings=settings,
                enabled_sources=sources,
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
                return await _render_right_sidebar(
                    request,
                    notebook_id=notebook_id,
                    view="notes",
                    error=f"Upstream returned HTTP {resp.status_code}.",
                )
            data = resp.json()
            choices = data.get("choices", []) if isinstance(data, dict) else []
            msg = (
                choices[0].get("message", {})
                if choices and isinstance(choices[0], dict)
                else {}
            )
            generated_text = str(msg.get("content", "")).strip()
            if not generated_text:
                return await _render_right_sidebar(
                    request,
                    notebook_id=notebook_id,
                    view="notes",
                    error="Model returned an empty briefing.",
                )
            await db.add_notebook_note(
                notebook_id,
                NotebookNoteCreateRequest(
                    title=note_title,
                    content=generated_text,
                    note_type=note_type,
                ),
            )
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                message=f"Generated {note_title}.",
            )
        except (
            httpx.HTTPError,
            LLMProxyError,
            ValueError,
            RuntimeError,
            OSError,
        ) as exc:
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error=public_error_message(
                    exc, fallback="Failed to generate notebook note."
                ),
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
            return await _render_right_sidebar(
                request, notebook_id=notebook_id, view="notes", error="Note not found."
            )
        return await _render_right_sidebar(
            request, notebook_id=notebook_id, view="notes", message="Deleted note."
        )

    @router.post(
        "/partials/notebooks/{notebook_id}/notes/from-message/{message_id}",
        response_class=HTMLResponse,
    )
    async def save_message_as_notebook_note_partial(
        notebook_id: int,
        message_id: int,
        request: Request,
    ) -> HTMLResponse:
        """Persist an existing Notebook assistant message verbatim as a Notebook note."""
        nb, msg = await asyncio.gather(
            db.get_notebook(notebook_id),
            db.get_chat_message(message_id),
        )
        if nb is None:
            return await _render_panel(request, error="Notebook not found.")
        if msg is None:
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error="Message not found.",
            )
        conv = await db.get_conversation(msg.conversation_id)
        if conv is None or conv.notebook_id != notebook_id:
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error="Message does not belong to this notebook.",
            )
        if not msg.content.strip():
            return await _render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error="Message content is empty.",
            )
        first_line = next(
            (
                ln.strip().lstrip("#*_ ").rstrip("*_ ").strip()
                for ln in msg.content.splitlines()
                if ln.strip()
            ),
            "",
        )
        note_title = (first_line[:80] or "Saved Note").strip()
        saved = await db.add_notebook_note(
            notebook_id,
            NotebookNoteCreateRequest(
                title=note_title,
                content=msg.content,
                note_type="note",
            ),
        )
        await db.record_audit_event(
            actor=actor_from_request(request),
            action="notebook.note.from_message",
            target=f"{notebook_id}:{saved.id}",
        )
        return await _render_right_sidebar(
            request,
            notebook_id=notebook_id,
            view="notes",
            message=f"Saved message to Notes as '{saved.title}'.",
        )

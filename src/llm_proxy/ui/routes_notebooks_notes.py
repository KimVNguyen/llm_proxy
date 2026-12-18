"""HTMX and JSON routes for Notebook Notes and Studio briefing generation."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError

from llm_proxy.catalog import parse_model_selection
from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.dispatch import acquire_and_prepare_upstream
from llm_proxy.models import (
    LLMProxyError,
    NotebookNoteCreateRequest,
    NotebookNoteType,
    NotebookNotFoundError,
    public_error_message,
)
from llm_proxy.net import build_upstream_client
from llm_proxy.notebooks_rag import select_notebook_studio_context
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.security import actor_from_request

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


def register_notebook_notes_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    settings: Settings,
    render_panel: Callable[..., Awaitable[HTMLResponse]],
    render_right_sidebar: Callable[..., Awaitable[HTMLResponse]],
) -> None:
    """Register Notebook Notes CRUD, quick-create, Monaco save, and Studio generation routes."""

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

    @router.post("/partials/notebooks/{notebook_id}/notes", response_class=HTMLResponse)
    async def create_notebook_note_partial(
        notebook_id: int, request: Request
    ) -> HTMLResponse:
        """Create a pinned note from an HTMX form submission."""
        form = await request.form()
        title = str(form.get("title", "")).strip() or "Pinned Note"
        content = str(form.get("content", "")).strip()
        try:
            payload = NotebookNoteCreateRequest(
                title=title, content=content, note_type="note"
            )
            saved = await db.add_notebook_note(notebook_id, payload)
        except (ValueError, ValidationError, NotebookNotFoundError) as exc:
            return await render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error=_clean_validation_error(exc),
            )
        return await render_right_sidebar(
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
        """Generate a Studio briefing note (summary, FAQ, briefing) from enabled sources."""
        form = await request.form()
        raw_type = str(form.get("note_type", "summary")).strip().lower()
        model = str(form.get("model", "")).strip()
        if raw_type not in _NOTE_PROMPTS:
            raw_type = "summary"
        note_type: NotebookNoteType = raw_type  # type: ignore[assignment]
        note_title, instruction = _NOTE_PROMPTS[raw_type]

        sources = [s for s in await db.list_notebook_sources(notebook_id) if s.enabled]
        if not sources:
            return await render_right_sidebar(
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
                return await render_right_sidebar(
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
                return await render_right_sidebar(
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
            return await render_right_sidebar(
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
            return await render_right_sidebar(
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
        """Delete a Notebook note and refresh the sidebar."""
        deleted = await db.delete_notebook_note(notebook_id, note_id)
        if not deleted:
            return await render_right_sidebar(
                request, notebook_id=notebook_id, view="notes", error="Note not found."
            )
        return await render_right_sidebar(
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
            return await render_panel(request, error="Notebook not found.")
        if msg is None:
            return await render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error="Message not found.",
            )
        conv = await db.get_conversation(msg.conversation_id)
        if conv is None or conv.notebook_id != notebook_id:
            return await render_right_sidebar(
                request,
                notebook_id=notebook_id,
                view="notes",
                error="Message does not belong to this notebook.",
            )
        if not msg.content.strip():
            return await render_right_sidebar(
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
        return await render_right_sidebar(
            request,
            notebook_id=notebook_id,
            view="notes",
            message=f"Saved message to Notes as '{saved.title}'.",
        )

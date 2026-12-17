"""Admin API routes for Gemini/NotebookLM-style Notebooks, Sources, and Notes."""

from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)

from llm_proxy.models import (
    ChatConversation,
    ConversationNotFoundError,
    NotebookNoteCreateRequest,
    NotebookNoteRecord,
    NotebookNotFoundError,
    NotebookRecord,
    NotebookSourceCreateRequest,
    NotebookSourceRecord,
    NotebookSourceToggleRequest,
    NotebookUpsertRequest,
)
from llm_proxy.notebooks_rag import (
    ingest_source_to_notebook,
    maybe_enqueue_notebook_index,
    save_conversation_as_notebook_source,
)
from llm_proxy.routes.nodes import require_api_key
from llm_proxy.security import actor_from_request

router = APIRouter(tags=["notebooks"])


@router.get(
    "/api/notebooks",
    response_model=list[NotebookRecord],
    dependencies=[Depends(require_api_key)],
)
async def list_notebooks(request: Request) -> list[NotebookRecord]:
    """List all Notebook workspaces."""
    return await request.app.state.db.list_notebooks()


@router.post(
    "/api/notebooks",
    response_model=NotebookRecord,
    dependencies=[Depends(require_api_key)],
)
async def create_notebook(
    payload: NotebookUpsertRequest,
    request: Request,
) -> NotebookRecord:
    """Create a new Notebook workspace."""
    db = request.app.state.db
    saved = await db.create_notebook(payload)
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.upsert",
        target=str(saved.id),
    )
    return saved


@router.get(
    "/api/notebooks/{notebook_id}",
    response_model=NotebookRecord,
    dependencies=[Depends(require_api_key)],
)
async def get_notebook(notebook_id: int, request: Request) -> NotebookRecord:
    """Fetch a single Notebook workspace by ID."""
    nb = await request.app.state.db.get_notebook(notebook_id)
    if nb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found")
    return nb


@router.patch(
    "/api/notebooks/{notebook_id}",
    response_model=NotebookRecord,
    dependencies=[Depends(require_api_key)],
)
async def update_notebook(
    notebook_id: int,
    payload: NotebookUpsertRequest,
    request: Request,
) -> NotebookRecord:
    """Update a Notebook workspace title or description."""
    db = request.app.state.db
    saved = await db.update_notebook(notebook_id, payload)
    if saved is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found")
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.upsert",
        target=str(notebook_id),
    )
    return saved


@router.delete(
    "/api/notebooks/{notebook_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_notebook(notebook_id: int, request: Request) -> Response:
    """Delete a Notebook workspace and its sources, chunks, and notes."""
    db = request.app.state.db
    deleted = await db.delete_notebook(notebook_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found")
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.delete",
        target=str(notebook_id),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/api/notebooks/{notebook_id}/sources",
    response_model=NotebookSourceRecord,
    dependencies=[Depends(require_api_key)],
)
async def add_notebook_source(
    notebook_id: int,
    payload: NotebookSourceCreateRequest,
    request: Request,
) -> NotebookSourceRecord:
    """Add a text/Markdown source to a Notebook and index its RAG chunks."""
    db = request.app.state.db
    try:
        saved = await db.add_notebook_source(notebook_id, payload)
    except NotebookNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found"
        ) from exc
    await maybe_enqueue_notebook_index(
        request.app.state,
        db,
        request.app.state.settings,
        notebook_id=notebook_id,
        source_id=saved.id,
    )
    saved = await db.get_notebook_source(notebook_id, saved.id) or saved
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.source.add",
        target=f"{notebook_id}:{saved.id}",
    )
    return saved


@router.post(
    "/api/notebooks/{notebook_id}/sources/upload",
    response_model=NotebookSourceRecord,
    dependencies=[Depends(require_api_key)],
)
async def upload_notebook_source(
    notebook_id: int,
    request: Request,
    file: Annotated[UploadFile, File()],
    title: Annotated[str, Form()] = "",
) -> NotebookSourceRecord:
    """Upload a .txt, .md, or .pdf source to a Notebook with security validation."""
    db = request.app.state.db
    raw_bytes = await file.read(5 * 1024 * 1024 + 1)
    try:
        saved = await ingest_source_to_notebook(
            db,
            notebook_id,
            title=title,
            raw_bytes=raw_bytes,
            filename=file.filename or "",
        )
    except NotebookNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found"
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    await maybe_enqueue_notebook_index(
        request.app.state,
        db,
        request.app.state.settings,
        notebook_id=notebook_id,
        source_id=saved.id,
    )
    saved = await db.get_notebook_source(notebook_id, saved.id) or saved
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.source.upload",
        target=f"{notebook_id}:{saved.id}",
        detail=f"chunks={saved.chunk_count}",
    )
    return saved


@router.patch(
    "/api/notebooks/{notebook_id}/sources/{source_id}",
    response_model=NotebookSourceRecord,
    dependencies=[Depends(require_api_key)],
)
async def toggle_notebook_source(
    notebook_id: int,
    source_id: int,
    payload: NotebookSourceToggleRequest,
    request: Request,
) -> NotebookSourceRecord:
    """Update a source's title, content, or enabled state inside a Notebook."""
    db = request.app.state.db
    text_changed = payload.title is not None or payload.content is not None
    saved = await db.update_notebook_source(
        notebook_id,
        source_id,
        title=payload.title,
        content=payload.content,
        enabled=payload.enabled,
    )
    if saved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook source not found"
        )
    if text_changed:
        await maybe_enqueue_notebook_index(
            request.app.state,
            db,
            request.app.state.settings,
            notebook_id=notebook_id,
            source_id=saved.id,
        )
        saved = await db.get_notebook_source(notebook_id, saved.id) or saved
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.source.update",
        target=f"{notebook_id}:{source_id}",
    )
    return saved


@router.delete(
    "/api/notebooks/{notebook_id}/sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_notebook_source(
    notebook_id: int,
    source_id: int,
    request: Request,
) -> Response:
    """Delete a source and its chunks from a Notebook."""
    deleted = await request.app.state.db.delete_notebook_source(notebook_id, source_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook source not found"
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/api/notebooks/{notebook_id}/notes",
    response_model=NotebookNoteRecord,
    dependencies=[Depends(require_api_key)],
)
async def create_notebook_note(
    notebook_id: int,
    payload: NotebookNoteCreateRequest,
    request: Request,
) -> NotebookNoteRecord:
    """Save or pin a note inside a Notebook."""
    try:
        saved = await request.app.state.db.add_notebook_note(notebook_id, payload)
    except NotebookNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found"
        ) from exc
    return saved


@router.delete(
    "/api/notebooks/{notebook_id}/notes/{note_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_notebook_note(
    notebook_id: int,
    note_id: int,
    request: Request,
) -> Response:
    """Delete a note from a Notebook."""
    deleted = await request.app.state.db.delete_notebook_note(notebook_id, note_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook note not found"
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/api/notebooks/{notebook_id}/chats/{conversation_id}",
    response_model=ChatConversation,
    dependencies=[Depends(require_api_key)],
)
async def assign_chat_to_notebook(
    notebook_id: int,
    conversation_id: int,
    request: Request,
) -> ChatConversation:
    """Move an existing conversation into a Notebook workspace."""
    db = request.app.state.db
    try:
        updated = await db.set_conversation_notebook(conversation_id, notebook_id)
    except NotebookNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found"
        ) from exc
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
        )
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.chat.assign",
        target=f"{notebook_id}:{conversation_id}",
    )
    return updated


@router.delete(
    "/api/notebooks/{notebook_id}/chats/{conversation_id}",
    response_model=ChatConversation,
    dependencies=[Depends(require_api_key)],
)
async def detach_chat_from_notebook(
    notebook_id: int,
    conversation_id: int,
    request: Request,
) -> ChatConversation:
    """Detach a conversation from a Notebook back into standalone Recent chats."""
    db = request.app.state.db
    existing = await db.get_conversation(conversation_id)
    if existing is None or existing.notebook_id != notebook_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found in notebook",
        )
    updated = await db.set_conversation_notebook(conversation_id, None)
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
        )
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.chat.detach",
        target=f"{notebook_id}:{conversation_id}",
    )
    return updated


@router.post(
    "/api/notebooks/{notebook_id}/sources/from-chat/{conversation_id}",
    response_model=NotebookSourceRecord,
    dependencies=[Depends(require_api_key)],
)
async def add_notebook_source_from_chat(
    notebook_id: int,
    conversation_id: int,
    request: Request,
) -> NotebookSourceRecord:
    """Save a chat conversation transcript as a searchable Markdown source in a Notebook."""
    db = request.app.state.db
    try:
        _conv, saved = await save_conversation_as_notebook_source(
            db,
            notebook_id=notebook_id,
            conversation_id=conversation_id,
        )
    except NotebookNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook not found"
        ) from exc
    except ConversationNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    await maybe_enqueue_notebook_index(
        request.app.state,
        db,
        request.app.state.settings,
        notebook_id=notebook_id,
        source_id=saved.id,
    )
    saved = await db.get_notebook_source(notebook_id, saved.id) or saved
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="notebook.source.from_chat",
        target=f"{notebook_id}:{saved.id}",
        detail=f"conversation_id={conversation_id},chunks={saved.chunk_count}",
    )
    return saved


@router.post(
    "/api/notebooks/{notebook_id}/sources/{source_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=NotebookSourceRecord,
    dependencies=[Depends(require_api_key)],
)
async def reindex_notebook_source(
    notebook_id: int,
    source_id: int,
    request: Request,
) -> NotebookSourceRecord:
    """Enqueue background LLM logical chunking and embedding for a Notebook source."""
    db = request.app.state.db
    existing = await db.get_notebook_source(notebook_id, source_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notebook source not found"
        )
    enqueued = await maybe_enqueue_notebook_index(
        request.app.state,
        db,
        request.app.state.settings,
        notebook_id=notebook_id,
        source_id=source_id,
        force=True,
    )
    if not enqueued:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notebook indexing queue is not configured",
        )
    updated = await db.get_notebook_source(notebook_id, source_id)
    return updated or existing

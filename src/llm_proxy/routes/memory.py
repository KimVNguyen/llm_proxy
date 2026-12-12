"""Admin API routes for persistent Memory Collections and RAG entries."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from llm_proxy.models import (
    MemoryCollectionNotFoundError,
    MemoryCollectionRecord,
    MemoryCollectionUpsertRequest,
    MemoryEntryRecord,
    MemoryEntryUpsertRequest,
)
from llm_proxy.routes.nodes import _require_slug, require_api_key
from llm_proxy.security import actor_from_request

router = APIRouter(tags=["memory"])


@router.get(
    "/api/memory/collections",
    response_model=list[MemoryCollectionRecord],
    dependencies=[Depends(require_api_key)],
)
async def list_memory_collections(request: Request) -> list[MemoryCollectionRecord]:
    """List all persistent memory collections."""
    return await request.app.state.db.list_memory_collections()


@router.put(
    "/api/memory/collections/{collection_name}",
    response_model=MemoryCollectionRecord,
    dependencies=[Depends(require_api_key)],
)
async def upsert_memory_collection(
    collection_name: str,
    payload: MemoryCollectionUpsertRequest,
    request: Request,
) -> MemoryCollectionRecord:
    """Create or update a persistent memory collection."""
    normalized = _require_slug(collection_name)
    db = request.app.state.db
    saved = await db.upsert_memory_collection(normalized, payload)
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="memory.collection.upsert",
        target=normalized,
    )
    return saved


@router.delete(
    "/api/memory/collections/{collection_name}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_memory_collection(collection_name: str, request: Request) -> Response:
    """Delete a persistent memory collection and its entries."""
    normalized = _require_slug(collection_name)
    db = request.app.state.db
    deleted = await db.delete_memory_collection(normalized)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory collection not found",
        )
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="memory.collection.delete",
        target=normalized,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/api/memory/collections/{collection_name}/entries",
    response_model=list[MemoryEntryRecord],
    dependencies=[Depends(require_api_key)],
)
async def list_memory_entries(
    collection_name: str,
    request: Request,
) -> list[MemoryEntryRecord]:
    """List all entries inside a memory collection."""
    normalized = _require_slug(collection_name)
    db = request.app.state.db
    if await db.get_memory_collection(normalized) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory collection not found",
        )
    return await db.list_memory_entries(normalized)


@router.post(
    "/api/memory/collections/{collection_name}/entries",
    response_model=MemoryEntryRecord,
    dependencies=[Depends(require_api_key)],
)
async def create_memory_entry(
    collection_name: str,
    payload: MemoryEntryUpsertRequest,
    request: Request,
) -> MemoryEntryRecord:
    """Create a memory entry inside an existing collection."""
    normalized = _require_slug(collection_name)
    db = request.app.state.db
    try:
        saved = await db.upsert_memory_entry(normalized, payload)
    except MemoryCollectionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory collection not found",
        ) from exc
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="memory.entry.upsert",
        target=f"{normalized}:{saved.id}",
    )
    return saved


@router.delete(
    "/api/memory/collections/{collection_name}/entries/{entry_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_memory_entry(
    collection_name: str,
    entry_id: int,
    request: Request,
) -> Response:
    """Delete a memory entry by ID within a collection."""
    normalized = _require_slug(collection_name)
    db = request.app.state.db
    deleted = await db.delete_memory_entry(normalized, entry_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory entry not found",
        )
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="memory.entry.delete",
        target=f"{normalized}:{entry_id}",
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)

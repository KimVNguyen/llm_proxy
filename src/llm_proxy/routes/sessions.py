"""Interactive session lease routes for keeping GPU nodes warm across user sessions."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from llm_proxy.models import (
    NodeBootTimeoutError,
    NodeNotFoundError,
    NoNodesConfiguredError,
    SessionCreateRequest,
    SessionHeartbeatRequest,
    SessionResponse,
)
from llm_proxy.routes.nodes import require_api_key

router = APIRouter(tags=["sessions"])


@router.post(
    "/api/sessions",
    response_model=SessionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_api_key)],
)
async def create_session(
    payload: SessionCreateRequest,
    request: Request,
) -> SessionResponse:
    """Wake the target GPU node and acquire a renewable session lease."""
    db = request.app.state.db
    power_manager = request.app.state.power_manager
    node_selector = request.app.state.node_selector

    try:
        node = await node_selector.select_node(payload.node)
    except NoNodesConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NodeNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc

    try:
        await power_manager.ensure_node_awake(node)
    except NodeBootTimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc)
        ) from exc

    lease = await db.acquire_lease(
        node_name=node.node_name,
        owner=f"session:{payload.owner.strip()}",
        ttl_seconds=payload.ttl_seconds,
    )
    return SessionResponse(
        session_id=lease.lease_id,
        node_name=lease.node_name,
        owner=lease.owner,
        expires_at=lease.expires_at,
    )


@router.get(
    "/api/sessions",
    response_model=list[SessionResponse],
    dependencies=[Depends(require_api_key)],
)
async def list_sessions(request: Request) -> list[SessionResponse]:
    """List all active node leases."""
    leases = await request.app.state.db.list_active_leases()
    return [
        SessionResponse(
            session_id=lease.lease_id,
            node_name=lease.node_name,
            owner=lease.owner,
            expires_at=lease.expires_at,
        )
        for lease in leases
    ]


@router.post(
    "/api/sessions/{session_id}/heartbeat",
    response_model=SessionResponse,
    dependencies=[Depends(require_api_key)],
)
async def heartbeat_session(
    session_id: UUID,
    request: Request,
    payload: SessionHeartbeatRequest | None = None,
) -> SessionResponse:
    """Extend an active session lease's expiration timestamp."""
    db = request.app.state.db
    ttl_seconds = payload.ttl_seconds if payload is not None else 300
    existing = await db.get_lease(session_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )

    refreshed = await db.refresh_lease(session_id, ttl_seconds)
    if not refreshed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )

    updated = await db.get_lease(session_id)
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )

    return SessionResponse(
        session_id=updated.lease_id,
        node_name=updated.node_name,
        owner=updated.owner,
        expires_at=updated.expires_at,
    )


@router.delete(
    "/api/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_session(session_id: UUID, request: Request) -> Response:
    """Release a session lease so the node's idle countdown can begin."""
    db = request.app.state.db
    existing = await db.get_lease(session_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )
    await db.release_lease(session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)

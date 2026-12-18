"""Node and instance management routes and Bearer authentication dependency."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from llm_proxy.app_state import AppStateDep
from llm_proxy.db import normalize_node_name
from llm_proxy.health import check_node_or_instances_health
from llm_proxy.models import (
    InstanceRecord,
    InstanceUpsertRequest,
    MacDiscoveryError,
    NodeBootTimeoutError,
    NodeNotFoundError,
    NodeRecord,
    NodeStatusResponse,
    NodeUpsertRequest,
    compute_seconds_until_idle,
    normalize_mac,
    validate_instance_upsert_request,
    validate_node_upsert_request,
)
from llm_proxy.security import actor_from_request, has_valid_bearer_api_key

router = APIRouter(tags=["nodes"])


def _require_slug(raw_name: str) -> str:
    try:
        return normalize_node_name(raw_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


async def require_api_key(request: Request, state: AppStateDep) -> str:
    """Validate constant-time Bearer token authentication."""
    if not has_valid_bearer_api_key(request, state.settings):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    auth_header = request.headers.get("authorization", "")
    _, _, token = auth_header.partition(" ")
    return token


@router.put(
    "/api/nodes/{node_name}",
    response_model=NodeRecord,
    dependencies=[Depends(require_api_key)],
)
async def upsert_node(
    node_name: str,
    payload: NodeUpsertRequest,
    request: Request,
) -> NodeRecord:
    """Create or update a managed GPU node with explicit MAC or ARP discovery."""
    normalized_name = _require_slug(node_name)

    try:
        validate_node_upsert_request(
            payload,
            allow_loopback=request.app.state.settings.allow_loopback_upstreams,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    if payload.mac_address is not None:
        try:
            normalize_mac(payload.mac_address)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    power_manager = request.app.state.power_manager
    db = request.app.state.db

    try:
        resolved_mac = await power_manager.resolve_mac_for_host(
            payload.host,
            payload.mac_address,
        )
        normalized_mac = normalize_mac(resolved_mac)
    except (MacDiscoveryError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    saved = await db.upsert_node(normalized_name, payload, normalized_mac)
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="node.upsert",
        target=normalized_name,
        detail=f"host={payload.host}",
    )
    return saved


@router.get(
    "/api/nodes",
    response_model=list[NodeRecord],
    dependencies=[Depends(require_api_key)],
)
async def list_nodes(request: Request) -> list[NodeRecord]:
    """List all managed GPU nodes."""
    return await request.app.state.db.list_nodes()


@router.get(
    "/api/nodes/{node_name}",
    response_model=NodeRecord,
    dependencies=[Depends(require_api_key)],
)
async def get_node(node_name: str, request: Request) -> NodeRecord:
    """Fetch a single managed GPU node by name."""
    normalized_name = _require_slug(node_name)
    node = await request.app.state.db.get_node(normalized_name)
    if node is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Node not found"
        )
    return node


@router.delete(
    "/api/nodes/{node_name}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_node(node_name: str, request: Request) -> Response:
    """Delete a managed GPU node."""
    normalized_name = _require_slug(node_name)
    deleted = await request.app.state.db.delete_node(normalized_name)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Node not found"
        )
    await request.app.state.db.record_audit_event(
        actor=actor_from_request(request),
        action="node.delete",
        target=normalized_name,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/api/nodes/{node_name}/wake",
    dependencies=[Depends(require_api_key)],
)
async def wake_node(node_name: str, request: Request) -> dict[str, str]:
    """Manually wake a managed GPU node and wait for LLM server readiness."""
    normalized_name = _require_slug(node_name)
    db = request.app.state.db
    power_manager = request.app.state.power_manager
    node = await db.get_node(normalized_name)
    if node is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Node not found"
        )

    try:
        await power_manager.ensure_node_awake(node)
    except NodeBootTimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc)
        ) from exc

    await db.record_audit_event(
        actor=actor_from_request(request),
        action="node.wake",
        target=normalized_name,
    )
    return {"node_name": normalized_name, "status": "awake"}


@router.get(
    "/api/nodes/{node_name}/status",
    response_model=NodeStatusResponse,
    dependencies=[Depends(require_api_key)],
)
async def node_status(node_name: str, request: Request) -> NodeStatusResponse:
    """Return live power, health, active DB lease count, and idle countdown."""
    normalized_name = _require_slug(node_name)
    db = request.app.state.db
    power_manager = request.app.state.power_manager
    node = await db.get_node(normalized_name)
    if node is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Node not found"
        )

    online = await power_manager.ping_host(node.host)
    llm_healthy = await check_node_or_instances_health(db, power_manager, node)
    active_leases = await db.count_active_leases(normalized_name)
    seconds_until_idle = compute_seconds_until_idle(
        active_leases,
        node.last_activity_at,
        node.idle_seconds,
    )

    return NodeStatusResponse(
        node_name=normalized_name,
        online=online,
        llm_healthy=llm_healthy,
        active_leases=active_leases,
        last_activity_at=node.last_activity_at,
        idle_seconds=node.idle_seconds,
        seconds_until_idle_shutdown=seconds_until_idle,
    )


@router.put(
    "/api/instances/{instance_name}",
    response_model=InstanceRecord,
    dependencies=[Depends(require_api_key)],
)
async def upsert_instance(
    instance_name: str,
    payload: InstanceUpsertRequest,
    request: Request,
) -> InstanceRecord:
    """Create or update an LLM instance associated with a GPU node."""
    normalized_instance = _require_slug(instance_name)
    _require_slug(payload.node_name)

    try:
        validate_instance_upsert_request(
            payload,
            allow_loopback=request.app.state.settings.allow_loopback_upstreams,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    try:
        saved = await request.app.state.db.upsert_instance(normalized_instance, payload)
    except NodeNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    await request.app.state.db.record_audit_event(
        actor=actor_from_request(request),
        action="instance.upsert",
        target=normalized_instance,
        detail=f"node={payload.node_name}"
        + (", api_key=updated" if payload.api_key else ""),
    )
    return saved


@router.get(
    "/api/instances",
    response_model=list[InstanceRecord],
    dependencies=[Depends(require_api_key)],
)
async def list_instances(
    request: Request,
    node_name: str | None = None,
) -> list[InstanceRecord]:
    """List all LLM instances, optionally filtered by parent node."""
    normalized_filter = _require_slug(node_name) if node_name is not None else None
    return await request.app.state.db.list_instances(node_name=normalized_filter)


@router.get(
    "/api/instances/{instance_name}",
    response_model=InstanceRecord,
    dependencies=[Depends(require_api_key)],
)
async def get_instance(instance_name: str, request: Request) -> InstanceRecord:
    """Fetch a single LLM instance by name."""
    normalized = _require_slug(instance_name)
    inst = await request.app.state.db.get_instance(normalized)
    if inst is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instance not found"
        )
    return inst


@router.delete(
    "/api/instances/{instance_name}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_instance(instance_name: str, request: Request) -> Response:
    """Delete an LLM instance by name."""
    normalized = _require_slug(instance_name)
    deleted = await request.app.state.db.delete_instance(normalized)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instance not found"
        )
    await request.app.state.db.record_audit_event(
        actor=actor_from_request(request),
        action="instance.delete",
        target=normalized,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/api/instances/sync",
    dependencies=[Depends(require_api_key)],
)
async def sync_all_instance_models(request: Request) -> dict[str, dict[str, list[str]]]:
    """Manually sync /v1/models across all enabled instances."""
    synced = await request.app.state.power_manager.sync_instance_models()
    return {"synced": synced}


@router.post(
    "/api/instances/{instance_name}/sync",
    dependencies=[Depends(require_api_key)],
)
async def sync_single_instance_models(
    instance_name: str,
    request: Request,
) -> dict[str, dict[str, list[str]]]:
    """Manually sync /v1/models for a single named instance."""
    normalized = _require_slug(instance_name)
    inst = await request.app.state.db.get_instance(normalized)
    if inst is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instance not found"
        )
    synced = await request.app.state.power_manager.sync_instance_models(
        instance_name=normalized
    )
    return {"synced": synced}

"""Admin API routes for MCP server registry management."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from llm_proxy.models import (
    McpServerRecord,
    McpServerUpsertRequest,
    validate_mcp_server_upsert_request,
)
from llm_proxy.routes.nodes import _require_slug, require_api_key
from llm_proxy.security import actor_from_request

router = APIRouter(tags=["mcp"])


@router.get(
    "/api/mcp-servers",
    response_model=list[McpServerRecord],
    dependencies=[Depends(require_api_key)],
)
async def list_mcp_servers(request: Request) -> list[McpServerRecord]:
    """List all configured MCP servers."""
    return await request.app.state.db.list_mcp_servers()


@router.get(
    "/api/mcp-servers/{server_name}",
    response_model=McpServerRecord,
    dependencies=[Depends(require_api_key)],
)
async def get_mcp_server(server_name: str, request: Request) -> McpServerRecord:
    """Fetch a single MCP server configuration by slug."""
    normalized_name = _require_slug(server_name)
    server = await request.app.state.db.get_mcp_server(normalized_name)
    if server is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found"
        )
    return server


@router.put(
    "/api/mcp-servers/{server_name}",
    response_model=McpServerRecord,
    dependencies=[Depends(require_api_key)],
)
async def upsert_mcp_server(
    server_name: str,
    payload: McpServerUpsertRequest,
    request: Request,
) -> McpServerRecord:
    """Create or update an MCP server configuration."""
    normalized_name = _require_slug(server_name)
    settings = request.app.state.settings
    if payload.transport == "stdio" and not settings.mcp_allow_stdio:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="stdio MCP transport is disabled by server configuration",
        )
    try:
        validate_mcp_server_upsert_request(
            payload,
            allow_loopback=settings.allow_loopback_upstreams,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    db = request.app.state.db
    saved = await db.upsert_mcp_server(normalized_name, payload)
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="mcp.upsert",
        target=normalized_name,
        detail=f"transport={payload.transport}",
    )
    return saved


@router.delete(
    "/api/mcp-servers/{server_name}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_mcp_server(server_name: str, request: Request) -> Response:
    """Delete a configured MCP server."""
    normalized_name = _require_slug(server_name)
    db = request.app.state.db
    deleted = await db.delete_mcp_server(normalized_name)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found"
        )
    await db.record_audit_event(
        actor=actor_from_request(request),
        action="mcp.delete",
        target=normalized_name,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)

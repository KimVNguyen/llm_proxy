"""Durable Procrastinate batch job enqueue and status polling routes."""

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status

from llm_proxy.db import NodeSelector
from llm_proxy.models import (
    BatchJobCreateRequest,
    BatchJobCreateResponse,
    BatchJobStatusResponse,
    InstanceNotFoundError,
    ModelNotFoundError,
    NodeNotFoundError,
    NoNodesConfiguredError,
    sanitize_model_name,
    validate_proxy_subpath,
)
from llm_proxy.protocols import DatabaseProtocol
from llm_proxy.routes.nodes import require_api_key

router = APIRouter(tags=["batch"])

_STATUS_MAP: dict[str, Literal["queued", "running", "completed", "failed"]] = {
    "queued": "queued",
    "running": "running",
    "waking": "running",
    "completed": "completed",
    "failed": "failed",
    "timeout": "failed",
}


async def enqueue_batch_request(
    *,
    db: DatabaseProtocol,
    node_selector: NodeSelector,
    batch_enqueue_fn: Callable[..., Awaitable[int]],
    node: str | None,
    path: str,
    payload: dict[str, Any],
) -> BatchJobCreateResponse:
    """Validate, persist, and enqueue a non-streaming batch LLM request."""
    cleaned_path = validate_proxy_subpath(path, require_v1_prefix=True)

    model = sanitize_model_name(str(payload.get("model", "")))
    selected_node, selected_inst = await node_selector.select_target(
        requested_node=node.strip() if node and node.strip() else None,
        model=model or None,
    )
    sanitized_payload = {**payload, "stream": False}
    if "model" in sanitized_payload:
        sanitized_payload["model"] = model
    req = await db.create_request(
        node_name=selected_node.node_name,
        instance_name=selected_inst.instance_name if selected_inst else "",
        path=cleaned_path,
        model=model,
        stream=False,
        status="queued",
        request_json=sanitized_payload,
    )
    job_id = await batch_enqueue_fn(
        req.id, selected_node.node_name, cleaned_path, sanitized_payload
    )
    await db.set_request_job_id(req.id, job_id)
    return BatchJobCreateResponse(
        job_id=job_id,
        request_id=req.id,
        node=selected_node.node_name,
        status="queued",
    )


@router.post(
    "/api/batch/jobs",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=BatchJobCreateResponse,
    dependencies=[Depends(require_api_key)],
)
async def create_batch_job(
    body: BatchJobCreateRequest,
    request: Request,
) -> BatchJobCreateResponse:
    """Enqueue a durable Procrastinate batch job."""
    batch_enqueue_fn = getattr(request.app.state, "batch_enqueue_fn", None)
    if batch_enqueue_fn is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Batch queue is not configured",
        )
    try:
        return await enqueue_batch_request(
            db=request.app.state.db,
            node_selector=request.app.state.node_selector,
            batch_enqueue_fn=batch_enqueue_fn,
            node=body.node,
            path=body.path,
            payload=body.payload,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except (NodeNotFoundError, InstanceNotFoundError, ModelNotFoundError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except NoNodesConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/api/batch/jobs/{job_id}",
    response_model=BatchJobStatusResponse,
    dependencies=[Depends(require_api_key)],
)
async def get_batch_job(job_id: int, request: Request) -> BatchJobStatusResponse:
    """Poll batch job status and result."""
    req = await request.app.state.db.get_request_by_job_id(job_id)
    if req is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Batch job not found"
        )
    mapped_status = _STATUS_MAP.get(req.status, "failed")
    return BatchJobStatusResponse(
        job_id=req.job_id if req.job_id is not None else job_id,
        request_id=req.id,
        node=req.node_name,
        path=req.path,
        status=mapped_status,
        response_json=req.response_json,
        error=req.error,
        created_at=req.created_at,
        completed_at=req.completed_at,
    )

"""HTMX UI routes for Request Log and Batch Queue tabs."""

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from llm_proxy.catalog import build_model_catalog
from llm_proxy.models import LLMProxyError, public_error_message
from llm_proxy.protocols import DatabaseProtocol
from llm_proxy.ui.controller import UIController, summarize_request_row

logger = logging.getLogger(__name__)


async def build_requests_context(
    db: DatabaseProtocol,
    *,
    mount_path: str,
    node_name: str | None,
    status: str | None,
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    """Assemble Request Log panel template context."""
    filter_node = node_name.strip() if node_name else ""
    filter_status = status.strip() if status else ""
    current_page = max(1, page)
    offset = (current_page - 1) * page_size
    nodes, reqs = await asyncio.gather(
        db.list_nodes(),
        db.list_requests(
            node_name=filter_node or None,
            status=filter_status or None,
            limit=page_size + 1,
            offset=offset,
        ),
    )
    has_next = len(reqs) > page_size
    visible = reqs[:page_size]
    return {
        "mount_path": mount_path,
        "nodes": nodes,
        "filter_node": filter_node,
        "filter_status": filter_status,
        "page": current_page,
        "has_prev": current_page > 1,
        "has_next": has_next,
        "request_rows": [summarize_request_row(req) for req in visible],
    }


async def build_batch_context(
    db: DatabaseProtocol,
    *,
    mount_path: str,
    page: int = 1,
    page_size: int = 20,
    list_only: bool = False,
    self_form: dict[str, Any] | None = None,
    batch_error: str | None = None,
    batch_message: str | None = None,
) -> dict[str, Any]:
    """Assemble Batch Queue panel template context."""
    current_page = max(1, page)
    offset = (current_page - 1) * page_size
    if list_only:
        nodes = []
        batch_model_options = []
        default_batch_model = ""
        reqs = await db.list_requests(
            batch_only=True, limit=page_size + 1, offset=offset
        )
    else:
        nodes, instances, reqs = await asyncio.gather(
            db.list_nodes(),
            db.list_instances(),
            db.list_requests(batch_only=True, limit=page_size + 1, offset=offset),
        )
        entries = build_model_catalog(instances, disambiguate_duplicates=False)
        batch_model_options = [{"id": e.option_id, "label": e.label} for e in entries]
        default_batch_model = (
            batch_model_options[0]["id"] if batch_model_options else ""
        )
    has_next = len(reqs) > page_size
    visible_reqs = reqs[:page_size]
    batch_jobs: list[dict[str, Any]] = []
    for req in visible_reqs:
        if req.job_id is not None:
            row = summarize_request_row(req)
            row["job_id"] = req.job_id
            batch_jobs.append(row)
    return {
        "mount_path": mount_path,
        "nodes": nodes,
        "batch_jobs": batch_jobs,
        "batch_page": current_page,
        "batch_has_prev": current_page > 1,
        "batch_has_next": has_next,
        "batch_model_options": batch_model_options,
        "default_batch_model": default_batch_model,
        "batch_form": self_form,
        "batch_error": batch_error,
        "batch_message": batch_message,
    }


async def build_queues_context(
    db: DatabaseProtocol,
    *,
    mount_path: str,
    queue_name: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 25,
    queue_error: str | None = None,
    queue_message: str | None = None,
) -> dict[str, Any]:
    """Assemble Processing Queues panel template context from Procrastinate tables."""
    filter_queue = queue_name.strip() if queue_name else ""
    filter_status = status.strip() if status else ""
    current_page = max(1, page)
    offset = (current_page - 1) * page_size
    summaries, jobs = await asyncio.gather(
        db.list_queue_summary(),
        db.list_queue_jobs(
            queue_name=filter_queue or None,
            status=filter_status or None,
            limit=page_size + 1,
            offset=offset,
        ),
    )
    has_next = len(jobs) > page_size
    visible_jobs = jobs[:page_size]
    available_queues = sorted(
        {
            *(s.queue_name for s in summaries),
            "llm_notebooks",
            "llm_batch",
        }
    )
    active_workers = max((s.active_workers for s in summaries), default=0)
    has_active_queue_jobs = any((s.todo + s.doing) > 0 for s in summaries) or any(
        j.status in {"todo", "doing"} for j in visible_jobs
    )
    return {
        "mount_path": mount_path,
        "queue_summaries": summaries,
        "queue_jobs": visible_jobs,
        "available_queues": available_queues,
        "filter_queue": filter_queue,
        "filter_status": filter_status,
        "queue_page": current_page,
        "queue_has_prev": current_page > 1,
        "queue_has_next": has_next,
        "active_workers": active_workers,
        "has_active_queue_jobs": has_active_queue_jobs,
        "queue_error": queue_error,
        "queue_message": queue_message,
    }


def register_logs_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    controller: UIController,
    templates: Jinja2Templates,
    mount_path: str,
) -> None:
    """Register Request Log and Batch Queue HTMX endpoints on router."""

    @router.get("/partials/requests", response_class=HTMLResponse)
    async def requests_partial(
        request: Request,
        node_name: str = "",
        status: str = "",
        page: int = 1,
    ) -> HTMLResponse:
        ctx = await build_requests_context(
            db,
            mount_path=mount_path,
            node_name=node_name,
            status=status,
            page=page,
        )
        return templates.TemplateResponse(
            request=request,
            name="_requests_panel.html",
            context=ctx,
        )

    @router.get("/partials/requests/{request_id}", response_class=HTMLResponse)
    async def request_detail_partial(request: Request, request_id: int) -> HTMLResponse:
        req = await db.get_request(request_id)
        if req is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Request not found",
            )
        return templates.TemplateResponse(
            request=request,
            name="_request_detail.html",
            context={"row": summarize_request_row(req, include_bodies=True)},
        )

    @router.get("/partials/batch", response_class=HTMLResponse)
    async def batch_partial(
        request: Request,
        list_only: int = 0,
        page: int = 1,
    ) -> HTMLResponse:
        ctx = await build_batch_context(
            db,
            mount_path=mount_path,
            page=page,
            list_only=bool(list_only),
        )
        return templates.TemplateResponse(
            request=request,
            name="_batch_jobs_list.html" if list_only else "_batch_panel.html",
            context=ctx,
        )

    @router.post("/partials/batch/{request_id}/cancel", response_class=HTMLResponse)
    async def cancel_batch_partial(request: Request, request_id: int) -> HTMLResponse:
        batch_error: str | None = None
        batch_message: str | None = None
        req = await db.get_request(request_id)
        if req is None:
            batch_error = f"Batch request #{request_id} not found."
        elif req.status in {"queued", "waking", "running"}:
            await db.complete_request(
                request_id, status="failed", error="Cancelled by user"
            )
            batch_message = f"Marked batch request #{request_id} as cancelled."
        else:
            batch_error = f"Batch request #{request_id} is already {req.status}."
        ctx = await build_batch_context(
            db,
            mount_path=mount_path,
            batch_error=batch_error,
            batch_message=batch_message,
        )
        return templates.TemplateResponse(
            request=request,
            name="_batch_panel.html",
            context=ctx,
        )

    @router.post("/partials/batch/{request_id}/retry", response_class=HTMLResponse)
    async def retry_batch_partial(request: Request, request_id: int) -> HTMLResponse:
        batch_error: str | None = None
        batch_message: str | None = None
        req = await db.get_request(request_id)
        if req is None:
            batch_error = f"Batch request #{request_id} not found."
        else:
            try:
                created = await controller.submit_batch_job(
                    node=req.node_name or None,
                    path=req.path,
                    payload_text=json.dumps(req.request_json),
                )
                batch_message = (
                    f"Retried batch request #{request_id} as job #{created.job_id} "
                    f"on '{created.node}'."
                )
            except (LLMProxyError, ValueError, TypeError, RuntimeError, OSError) as exc:
                if isinstance(exc, (TypeError, RuntimeError, OSError)):
                    logger.warning("UI batch retry error: %s", exc)
                batch_error = public_error_message(
                    exc, fallback="Batch retry failed; check server logs."
                )
        ctx = await build_batch_context(
            db,
            mount_path=mount_path,
            batch_error=batch_error,
            batch_message=batch_message,
        )
        return templates.TemplateResponse(
            request=request,
            name="_batch_panel.html",
            context=ctx,
        )

    @router.post("/partials/batch/submit", response_class=HTMLResponse)
    async def submit_batch_partial(
        request: Request,
        node: str = Form(""),
        path: str = Form("/v1/chat/completions"),
        payload_text: str = Form("{}"),
    ) -> HTMLResponse:
        batch_form: dict[str, Any] | None = {
            "node": node,
            "path": path,
            "payload_text": payload_text,
        }
        batch_error: str | None = None
        batch_message: str | None = None
        try:
            created = await controller.submit_batch_job(
                node=node.strip() or None,
                path=path.strip(),
                payload_text=payload_text,
            )
            batch_message = (
                f"Enqueued batch job #{created.job_id} on '{created.node}' "
                f"(request #{created.request_id})."
            )
            batch_form = None
        except (LLMProxyError, ValueError, TypeError, RuntimeError, OSError) as exc:
            if isinstance(exc, (TypeError, RuntimeError, OSError)):
                logger.warning("UI batch submit error: %s", exc)
            batch_error = public_error_message(
                exc, fallback="Batch submission failed; check server logs."
            )

        ctx = await build_batch_context(
            db,
            mount_path=mount_path,
            self_form=batch_form,
            batch_error=batch_error,
            batch_message=batch_message,
        )
        return templates.TemplateResponse(
            request=request,
            name="_batch_panel.html",
            context=ctx,
        )

    @router.get("/partials/queues", response_class=HTMLResponse)
    async def queues_partial(
        request: Request,
        queue_name: str = "",
        status: str = "",
        page: int = 1,
    ) -> HTMLResponse:
        """Render the Processing Queues panel with optional queue/status filters."""
        ctx = await build_queues_context(
            db,
            mount_path=mount_path,
            queue_name=queue_name,
            status=status,
            page=page,
        )
        return templates.TemplateResponse(
            request=request,
            name="_queues_panel.html",
            context=ctx,
        )

    @router.post("/partials/queues/{job_id}/cancel", response_class=HTMLResponse)
    async def cancel_queue_job_partial(
        request: Request,
        job_id: int,
        queue_name: str = "",
        status: str = "",
        page: int = 1,
    ) -> HTMLResponse:
        """Cancel a queued Procrastinate job or request abort on a running job."""
        outcome = await db.cancel_queue_job(job_id)
        queue_message: str | None = None
        queue_error: str | None = None
        if outcome == "cancelled":
            queue_message = f"Cancelled queued job #{job_id}."
        elif outcome == "aborting":
            queue_message = f"Requested abort for running job #{job_id}."
        else:
            queue_error = f"Job #{job_id} is no longer queued or running."
        ctx = await build_queues_context(
            db,
            mount_path=mount_path,
            queue_name=queue_name,
            status=status,
            page=page,
            queue_error=queue_error,
            queue_message=queue_message,
        )
        return templates.TemplateResponse(
            request=request,
            name="_queues_panel.html",
            context=ctx,
        )

    @router.post("/partials/queues/{job_id}/retry", response_class=HTMLResponse)
    async def retry_queue_job_partial(
        request: Request,
        job_id: int,
        queue_name: str = "",
        status: str = "",
        page: int = 1,
    ) -> HTMLResponse:
        """Re-queue a failed, cancelled, or aborted Procrastinate job."""
        retried = await db.retry_queue_job(job_id)
        ctx = await build_queues_context(
            db,
            mount_path=mount_path,
            queue_name=queue_name,
            status=status,
            page=page,
            queue_error=None if retried else f"Job #{job_id} cannot be retried.",
            queue_message=f"Re-queued job #{job_id}." if retried else None,
        )
        return templates.TemplateResponse(
            request=request,
            name="_queues_panel.html",
            context=ctx,
        )

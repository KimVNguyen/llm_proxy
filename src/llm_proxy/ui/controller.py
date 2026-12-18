"""Dashboard UI controller, request row formatter, and countdown formatting."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from llm_proxy.db import NodeSelector, normalize_node_name
from llm_proxy.models import (
    ActiveLeaseError,
    BatchJobCreateResponse,
    InstanceRecord,
    InstanceUpsertRequest,
    NodeLease,
    NodeNotFoundError,
    NodeRecord,
    NodeStatusResponse,
    NodeUpsertRequest,
    RequestRecord,
    compute_seconds_until_idle,
    normalize_mac,
    validate_instance_upsert_request,
    validate_node_upsert_request,
)
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.routes.batch import enqueue_batch_request
from llm_proxy.ui.status_cache import StatusSnapshotCache

logger = logging.getLogger(__name__)


def format_idle_countdown(
    active_leases: int,
    last_activity_at: datetime,
    idle_seconds: int,
    now: datetime,
) -> str:
    """Format human-readable lease or idle-shutdown countdown text."""
    seconds = compute_seconds_until_idle(
        active_leases,
        last_activity_at,
        idle_seconds,
        now=now,
    )
    if seconds is None:
        return f"{active_leases} active lease(s)"
    remaining = int(seconds)
    if remaining == 0:
        return "Idle — eligible for shutdown"
    return f"Idle shutdown in {remaining}s"


def summarize_request_row(
    req: RequestRecord,
    *,
    include_bodies: bool = False,
) -> dict[str, Any]:
    """Produce a concise table-ready summary for a logged llm_requests row."""
    preview = ""
    if req.error:
        preview = req.error
    elif req.assembled_text:
        preview = req.assembled_text
    elif req.response_json is not None:
        choices = req.response_json.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                msg = first.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    preview = msg["content"]
        if not preview:
            preview = json.dumps(req.response_json)

    badge_class = {
        "completed": "badge-healthy",
        "running": "badge-online",
        "queued": "badge-online",
    }.get(req.status, "badge-sleeping")
    if req.status in {"failed", "timeout"}:
        badge_class = "badge-danger"

    summary_row: dict[str, Any] = {
        "id": req.id,
        "node_name": req.node_name,
        "instance_name": req.instance_name,
        "path": req.path,
        "model": req.model,
        "stream": req.stream,
        "status": req.status,
        "badge_class": badge_class,
        "preview": preview[:200],
        "error": (req.error or "")[:300] if not include_bodies else (req.error or ""),
        "created_at": req.created_at,
    }
    if include_bodies:
        summary_row["request_pretty"] = json.dumps(req.request_json, indent=2)
        summary_row["response_pretty"] = (
            json.dumps(req.response_json, indent=2)
            if req.response_json is not None
            else ""
        )
        summary_row["assembled_text"] = req.assembled_text or ""
    return summary_row


class UIController:
    """Application controller mediating HTMX UI actions and backend services."""

    def __init__(
        self,
        db: DatabaseProtocol,
        power_manager: PowerManagerProtocol,
        batch_enqueue_fn: Callable[..., Awaitable[int]] | None = None,
        status_cache: StatusSnapshotCache | None = None,
        node_selector: NodeSelector | None = None,
        allow_loopback_upstreams: bool = False,
    ) -> None:
        self.db = db
        self.power_manager = power_manager
        self.batch_enqueue_fn = batch_enqueue_fn
        self.status_cache = (
            status_cache if status_cache is not None else StatusSnapshotCache()
        )
        self.node_selector = (
            node_selector if node_selector is not None else NodeSelector(db)
        )
        self.allow_loopback_upstreams = allow_loopback_upstreams
        self._bg_wake_tasks: set[asyncio.Task[None]] = set()

    async def load_dashboard_state(self) -> dict[str, Any]:
        """Load nodes and recent requests for the dashboard."""
        nodes = await self.db.list_nodes()
        requests = await self.db.list_requests(limit=50)
        return {"nodes": nodes, "requests": requests}

    async def load_node_statuses(
        self,
        nodes: list[NodeRecord],
        *,
        fresh: bool = False,
    ) -> dict[str, NodeStatusResponse]:
        """Return node statuses from snapshot cache or live probes when fresh=True."""
        if not nodes:
            return {}

        now = datetime.now(UTC)

        async def _probe(node: NodeRecord) -> tuple[str, NodeStatusResponse]:
            cached = None if fresh else self.status_cache.get(node.node_name)
            if cached is not None:
                online, healthy = cached
                active_leases = await self.db.count_active_leases(node.node_name)
            else:
                (online, healthy), active_leases = await asyncio.gather(
                    self.status_cache.refresh_node(node, self.power_manager),
                    self.db.count_active_leases(node.node_name),
                )

            seconds_until_idle = compute_seconds_until_idle(
                active_leases,
                node.last_activity_at,
                node.idle_seconds,
                now=now,
            )
            return (
                node.node_name,
                NodeStatusResponse(
                    node_name=node.node_name,
                    online=online,
                    llm_healthy=healthy,
                    active_leases=active_leases,
                    last_activity_at=node.last_activity_at,
                    idle_seconds=node.idle_seconds,
                    seconds_until_idle_shutdown=seconds_until_idle,
                ),
            )

        pairs = await asyncio.gather(*(_probe(node) for node in nodes))
        return dict(pairs)

    async def save_node(self, node_name: str, payload: NodeUpsertRequest) -> NodeRecord:
        """Create or update a managed node from the UI form."""
        normalized_name = normalize_node_name(node_name)
        validate_node_upsert_request(
            payload,
            allow_loopback=self.allow_loopback_upstreams,
        )
        if payload.mac_address is not None:
            normalize_mac(payload.mac_address)
        resolved_mac = await self.power_manager.resolve_mac_for_host(
            payload.host,
            payload.mac_address,
        )
        normalized_mac = normalize_mac(resolved_mac)
        return await self.db.upsert_node(normalized_name, payload, normalized_mac)

    async def delete_node(self, node_name: str) -> bool:
        """Delete a managed node from the UI."""
        normalized_name = normalize_node_name(node_name)
        return await self.db.delete_node(normalized_name)

    async def save_instance(
        self,
        instance_name: str,
        payload: InstanceUpsertRequest,
    ) -> InstanceRecord:
        """Validate, save, and sync models for an LLM instance."""
        normalized_inst = normalize_node_name(instance_name)
        normalized_node = normalize_node_name(payload.node_name)
        clean_payload = payload.model_copy(update={"node_name": normalized_node})
        validate_instance_upsert_request(
            clean_payload,
            allow_loopback=self.allow_loopback_upstreams,
        )
        saved = await self.db.upsert_instance(normalized_inst, clean_payload)
        if saved.enabled:
            await self.power_manager.sync_instance_models(
                instance_name=saved.instance_name
            )
        return saved

    async def delete_instance(self, instance_name: str) -> tuple[str, bool]:
        """Delete an LLM instance by normalized name."""
        normalized = normalize_node_name(instance_name)
        deleted = await self.db.delete_instance(normalized)
        return normalized, deleted

    async def revoke_lease(self, lease_id: UUID) -> NodeLease | None:
        """Release an active lease if still present and return the revoked lease."""
        existing = await self.db.get_lease(lease_id)
        if existing is None:
            return None
        await self.db.release_lease(lease_id)
        return existing

    async def wake_node(self, node_name: str) -> NodeStatusResponse:
        """Trigger manual WoL wake and return updated node status."""
        normalized = normalize_node_name(node_name)
        node = await self.db.get_node(normalized)
        if node is None:
            raise NodeNotFoundError(f"Unknown node: {normalized}")
        await self.power_manager.ensure_node_awake(node)
        active_leases = await self.db.count_active_leases(normalized)
        seconds_until_idle = compute_seconds_until_idle(
            active_leases,
            node.last_activity_at,
            node.idle_seconds,
        )
        return NodeStatusResponse(
            node_name=normalized,
            online=True,
            llm_healthy=True,
            active_leases=active_leases,
            last_activity_at=node.last_activity_at,
            idle_seconds=node.idle_seconds,
            seconds_until_idle_shutdown=seconds_until_idle,
        )

    async def start_wake_node(self, node_name: str) -> None:
        """Kick off WoL wake in the background so UI requests return immediately."""
        normalized = normalize_node_name(node_name)
        node = await self.db.get_node(normalized)
        if node is None:
            raise NodeNotFoundError(f"Unknown node: {normalized}")

        task = asyncio.create_task(self.power_manager.ensure_node_awake(node))
        self._bg_wake_tasks.add(task)

        def _on_done(done_task: asyncio.Task[None]) -> None:
            self._bg_wake_tasks.discard(done_task)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    logger.warning("Background wake failed for %s: %s", normalized, exc)

        task.add_done_callback(_on_done)

    async def shutdown_node(self, node_name: str, *, force: bool = False) -> None:
        """Power off a node, refusing if active leases exist unless force=True."""
        normalized = normalize_node_name(node_name)
        node = await self.db.get_node(normalized)
        if node is None:
            raise NodeNotFoundError(f"Unknown node: {normalized}")
        active_leases = await self.db.count_active_leases(normalized)
        if active_leases > 0 and not force:
            raise ActiveLeaseError(
                f"Cannot shut down {normalized}: {active_leases} active lease(s) held"
            )
        await self.power_manager.poweroff_node(node)

    async def submit_batch_job(
        self,
        *,
        node: str | None,
        path: str,
        payload_text: str,
    ) -> BatchJobCreateResponse:
        """Parse JSON payload text, force stream=False, and enqueue a batch job."""
        try:
            parsed = json.loads(payload_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise TypeError("Payload JSON must be an object")
        if self.batch_enqueue_fn is None:
            raise RuntimeError("Batch queue is not configured")
        return await enqueue_batch_request(
            db=self.db,
            node_selector=self.node_selector,
            batch_enqueue_fn=self.batch_enqueue_fn,
            node=node,
            path=path,
            payload=parsed,
        )

"""Shared upstream dispatch pipeline: bounded queue, DB execution slot, lease, wake, and target."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from llm_proxy.models import InstanceRecord, NodeRecord, QueueFullError
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.upstream import UpstreamTarget, resolve_upstream_target


class NodeQueue:
    """In-memory bounded per-node concurrency semaphore and waiting queue."""

    def __init__(self, max_active: int, max_queued: int) -> None:
        self.max_active = max_active
        self.max_queued = max_queued
        self.waiting = 0
        self._active = 0
        self._semaphore = asyncio.Semaphore(max_active)

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        """Wait for an active execution slot or raise QueueFullError immediately."""
        if self._active < self.max_active and not self._semaphore.locked():
            await self._semaphore.acquire()
        else:
            if self.waiting >= self.max_queued:
                raise QueueFullError("Queue full")
            self.waiting += 1
            try:
                await self._semaphore.acquire()
            finally:
                self.waiting -= 1

        self._active += 1
        try:
            yield
        finally:
            self._active -= 1
            self._semaphore.release()


def get_node_queue(
    app_state: Any,
    queue_key: str,
    max_active: int,
    max_queued: int,
) -> NodeQueue:
    """Fetch or create the concurrency queue for a node or instance."""
    queues: dict[str, NodeQueue] | None = getattr(app_state, "node_queues", None)
    if queues is None:
        queues = {}
        app_state.node_queues = queues
    existing = queues.get(queue_key)
    if (
        existing is None
        or existing.max_active != max_active
        or existing.max_queued != max_queued
    ):
        existing = NodeQueue(max_active=max_active, max_queued=max_queued)
        queues[queue_key] = existing
    return existing


def _resolve_queue_params(
    node: NodeRecord,
    instance: InstanceRecord | None,
) -> tuple[str, int, int]:
    """Return (queue_key, max_active, max_queued) for an instance or node."""
    queue_key = f"instance:{instance.instance_name}" if instance else node.node_name
    max_active = instance.max_active if instance else node.max_active
    max_queued = instance.max_queued if instance else node.max_queued
    return queue_key, max_active, max_queued


@asynccontextmanager
async def acquire_execution_slot(
    *,
    db: DatabaseProtocol,
    node: NodeRecord,
    instance: InstanceRecord | None,
    app_state: Any = None,
    use_memory_queue: bool = True,
) -> AsyncIterator[str]:
    """Acquire bounded in-memory queue and cross-process DB advisory execution slot."""
    queue_key, max_active, max_queued = _resolve_queue_params(node, instance)
    async with AsyncExitStack() as slot_stack:
        if use_memory_queue and app_state is not None:
            node_queue = get_node_queue(app_state, queue_key, max_active, max_queued)
            await slot_stack.enter_async_context(node_queue.acquire())

        hold_slot = getattr(db, "hold_execution_slot", None)
        if hold_slot is not None:
            await slot_stack.enter_async_context(hold_slot(queue_key, max_active))

        yield queue_key


@dataclass(frozen=True)
class PreparedUpstreamSession:
    """Result of acquiring queue/slot/lease, waking the node, and resolving target."""

    node: NodeRecord
    instance: InstanceRecord | None
    queue_key: str
    target: UpstreamTarget


async def acquire_and_prepare_upstream(
    stack: AsyncExitStack,
    *,
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    node: NodeRecord,
    instance: InstanceRecord | None,
    path: str,
    model: str = "",
    query: str = "",
    lease_owner: str = "proxy",
    request_id: int | None = None,
    app_state: Any = None,
    use_memory_queue: bool = True,
    acquire_slot: bool = True,
    on_waking: Callable[[NodeRecord], None] | None = None,
) -> PreparedUpstreamSession:
    """Acquire concurrency gate, DB slot, lease, wake node, and resolve upstream target."""
    queue_key, _max_active, _max_queued = _resolve_queue_params(node, instance)
    if acquire_slot:
        await stack.enter_async_context(
            acquire_execution_slot(
                db=db,
                node=node,
                instance=instance,
                app_state=app_state,
                use_memory_queue=use_memory_queue,
            )
        )

    status_cache = (
        getattr(app_state, "status_cache", None) if app_state is not None else None
    )
    is_warm = (
        status_cache is not None
        and hasattr(status_cache, "is_fresh_healthy")
        and status_cache.is_fresh_healthy(
            node.node_name,
            instance.instance_name if instance is not None else None,
            max_age_seconds=10.0,
        )
    )

    if not is_warm and on_waking is not None:
        on_waking(node)

    await stack.enter_async_context(
        power_manager.hold_lease(
            node.node_name, owner=lease_owner, request_id=request_id
        )
    )
    if not is_warm:
        if instance is not None:
            await power_manager.ensure_node_awake(node, instance=instance)
        else:
            await power_manager.ensure_node_awake(node)

    target = await resolve_upstream_target(
        db,
        node,
        instance,
        path,
        model=model,
        query=query,
    )
    return PreparedUpstreamSession(
        node=node,
        instance=instance,
        queue_key=queue_key,
        target=target,
    )

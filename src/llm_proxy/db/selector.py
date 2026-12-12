"""GPU node and LLM instance target selection helpers."""

import asyncio

from llm_proxy.catalog import select_instance_for_model
from llm_proxy.db.schema import normalize_node_name
from llm_proxy.models import (
    InstanceNotFoundError,
    InstanceRecord,
    ModelNotFoundError,
    NodeNotFoundError,
    NodeRecord,
    NoNodesConfiguredError,
    sanitize_model_name,
)
from llm_proxy.protocols import DatabaseProtocol

__all__ = ["NodeSelector", "select_instance_for_model"]


class NodeSelector:
    """Selects the target GPU node and instance for OpenAI-compatible requests."""

    def __init__(self, db: DatabaseProtocol) -> None:
        self.db = db
        self._lock = asyncio.Lock()
        self._index = 0

    async def select_node(self, requested_node: str | None = None) -> NodeRecord:
        """Resolve an explicit node or pick an active node (round-robin ready)."""
        if requested_node is not None:
            normalized = normalize_node_name(requested_node)
            node = await self.db.get_node(normalized)
            if node is None:
                raise NodeNotFoundError(f"Unknown node: {normalized}")
            return node

        nodes = await self.db.list_nodes()
        if not nodes:
            raise NoNodesConfiguredError("No GPU nodes are registered")
        if len(nodes) == 1:
            return nodes[0]

        async with self._lock:
            chosen = nodes[self._index % len(nodes)]
            self._index += 1
        return chosen

    async def select_target(
        self,
        *,
        requested_node: str | None = None,
        requested_instance: str | None = None,
        model: str | None = None,
    ) -> tuple[NodeRecord, InstanceRecord | None]:
        """Resolve (node, instance) by instance header, model name, or node fallback."""
        if requested_instance is not None:
            inst_name = normalize_node_name(requested_instance)
            inst = await self.db.get_instance(inst_name)
            if inst is None:
                raise InstanceNotFoundError(f"Unknown instance: {inst_name}")
            if not inst.enabled:
                raise InstanceNotFoundError(f"Instance {inst_name!r} is disabled")
            node = await self.db.get_node(inst.node_name)
            if node is None:
                raise NodeNotFoundError(f"Unknown node: {inst.node_name}")
            return node, inst

        node_filter: str | None = None
        if requested_node is not None:
            node_filter = normalize_node_name(requested_node)
            explicit_node = await self.db.get_node(node_filter)
            if explicit_node is None:
                raise NodeNotFoundError(f"Unknown node: {node_filter}")

        all_instances = await self.db.list_instances(node_name=node_filter)
        enabled_instances = [i for i in all_instances if i.enabled]

        candidates: list[InstanceRecord] = []
        if model:
            normalized_model = sanitize_model_name(model)
            candidates = [
                i
                for i in enabled_instances
                if i.model_name == normalized_model or normalized_model in i.models
            ]
            if not candidates and all_instances:
                raise ModelNotFoundError(
                    f"Model {normalized_model!r} is not served by any enabled instance"
                )
        else:
            candidates = enabled_instances

        if candidates:
            async with self._lock:
                chosen_inst = candidates[self._index % len(candidates)]
                self._index += 1
            parent_node = await self.db.get_node(chosen_inst.node_name)
            if parent_node is None:
                raise NodeNotFoundError(f"Unknown node: {chosen_inst.node_name}")
            return parent_node, chosen_inst

        fallback_node = await self.select_node(requested_node)
        return fallback_node, None

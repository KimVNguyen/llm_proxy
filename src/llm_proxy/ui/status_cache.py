"""In-memory snapshot cache of GPU node online status and instance health."""

import asyncio
import time

from llm_proxy.models import InstanceRecord, NodeRecord
from llm_proxy.protocols import PowerManagerProtocol


class StatusSnapshotCache:
    """In-memory background-refreshed snapshot of node online and instance health."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[bool, bool]] = {}
        self._instance_entries: dict[str, bool] = {}
        self._probe_times: dict[str, float] = {}
        self._instance_probe_times: dict[str, float] = {}
        self._instance_nodes: dict[str, str] = {}

    def get(self, node_name: str) -> tuple[bool, bool] | None:
        """Return cached (online, llm_healthy) status for a node."""
        return self._entries.get(node_name)

    def set(self, node_name: str, online: bool, llm_healthy: bool) -> None:
        """Store cached (online, llm_healthy) status for a node."""
        self._entries[node_name] = (online, llm_healthy)

    def get_instance(self, instance_name: str) -> bool | None:
        """Return cached health status for an LLM instance."""
        return self._instance_entries.get(instance_name)

    def set_instance(self, instance_name: str, healthy: bool) -> None:
        """Store cached health status for an LLM instance."""
        self._instance_entries[instance_name] = healthy

    def invalidate(self, node_name: str) -> None:
        """Clear cached health timestamps for a node and its instances after a transport failure."""
        self._entries.pop(node_name, None)
        self._probe_times.pop(node_name, None)
        for inst_name, owner_node in list(self._instance_nodes.items()):
            if owner_node == node_name:
                self._instance_entries.pop(inst_name, None)
                self._instance_probe_times.pop(inst_name, None)

    def is_fresh_healthy(
        self,
        node_name: str,
        instance_name: str | None = None,
        *,
        max_age_seconds: float = 10.0,
    ) -> bool:
        """Return True if real background/fresh probes recently confirmed this target healthy."""
        if max_age_seconds <= 0:
            return False
        now = time.monotonic()
        node_ts = self._probe_times.get(node_name)
        node_state = self._entries.get(node_name)
        if node_ts is None or node_state is None or not node_state[0]:
            return False
        if (now - node_ts) > max_age_seconds:
            return False
        if instance_name is not None:
            inst_ts = self._instance_probe_times.get(instance_name)
            inst_ok = self._instance_entries.get(instance_name)
            return (
                bool(inst_ok)
                and inst_ts is not None
                and (now - inst_ts) <= max_age_seconds
            )
        return bool(node_state[1])

    async def refresh_node(
        self,
        node: NodeRecord,
        power_manager: PowerManagerProtocol,
        *,
        ping_only_if_ssh_closed: bool = False,
    ) -> tuple[bool, bool]:
        """Probe a single node's reachability and LLM health and update cache."""

        async def _check_health_fast() -> bool:
            try:
                return bool(
                    await asyncio.wait_for(
                        power_manager.check_llm_health(node),
                        timeout=1.0,
                    )
                )
            except TimeoutError:
                return False

        check_ssh = getattr(power_manager, "check_ssh_port", None)
        if check_ssh is not None:
            if ping_only_if_ssh_closed:
                ssh_open = bool(await check_ssh(node.host, 22, 1.0))
                ping_ok = (
                    True
                    if ssh_open
                    else bool(await power_manager.ping_host(node.host, 1))
                )
            else:
                ping_ok, ssh_open = await asyncio.gather(
                    power_manager.ping_host(node.host, 1),
                    check_ssh(node.host, 22, 1.0),
                )
            online = bool(ping_ok or ssh_open)
            healthy = await _check_health_fast() if ssh_open else False
        else:
            ping_ok = await power_manager.ping_host(node.host, 1)
            online = bool(ping_ok)
            healthy = await _check_health_fast() if online else False
        snapshot = (online, healthy)
        self._entries[node.node_name] = snapshot
        self._probe_times[node.node_name] = time.monotonic()
        return snapshot

    async def refresh_all(
        self,
        nodes: list[NodeRecord],
        power_manager: PowerManagerProtocol,
        instances: list[InstanceRecord] | None = None,
        *,
        ping_only_if_ssh_closed: bool = False,
    ) -> None:
        """Refresh cached status for all nodes and optional child instances."""
        if not nodes:
            self._entries.clear()
            self._instance_entries.clear()
            self._probe_times.clear()
            self._instance_probe_times.clear()
            self._instance_nodes.clear()
            return
        results = await asyncio.gather(
            *(
                self.refresh_node(
                    node,
                    power_manager,
                    ping_only_if_ssh_closed=ping_only_if_ssh_closed,
                )
                for node in nodes
            ),
            return_exceptions=True,
        )
        valid_names = {n.node_name for n in nodes}
        for stale in list(self._entries):
            if stale not in valid_names:
                del self._entries[stale]
                self._probe_times.pop(stale, None)
        for node, res in zip(nodes, results, strict=True):
            if isinstance(res, Exception):
                self._entries.setdefault(node.node_name, (False, False))

        if instances is not None:
            await self._refresh_instances(instances, power_manager)
            for node in nodes:
                if not node.llm_base_url.strip():
                    cached = self._entries.get(node.node_name)
                    if cached is not None:
                        any_inst = any(
                            bool(self._instance_entries.get(inst.instance_name))
                            for inst in instances
                            if inst.node_name == node.node_name and inst.enabled
                        )
                        self._entries[node.node_name] = (cached[0], any_inst)

    async def _refresh_instances(
        self,
        instances: list[InstanceRecord],
        power_manager: PowerManagerProtocol,
    ) -> None:
        valid_inst_names = {i.instance_name for i in instances}
        for stale in list(self._instance_entries):
            if stale not in valid_inst_names:
                del self._instance_entries[stale]
                self._instance_probe_times.pop(stale, None)
                self._instance_nodes.pop(stale, None)

        check_inst = getattr(power_manager, "check_instance_health", None)
        if check_inst is None:
            return

        async def _probe_instance(inst: InstanceRecord) -> tuple[str, str, bool]:
            node_state = self._entries.get(inst.node_name)
            node_online = bool(node_state and node_state[0])
            if not inst.enabled or not node_online:
                return inst.instance_name, inst.node_name, False
            try:
                ok = bool(await asyncio.wait_for(check_inst(inst), timeout=1.0))
                return inst.instance_name, inst.node_name, ok
            except (TimeoutError, OSError, RuntimeError):
                return inst.instance_name, inst.node_name, False

        inst_results = await asyncio.gather(
            *(_probe_instance(inst) for inst in instances)
        )
        now = time.monotonic()
        for name, node_name, ok in inst_results:
            self._instance_entries[name] = ok
            self._instance_nodes[name] = node_name
            self._instance_probe_times[name] = now

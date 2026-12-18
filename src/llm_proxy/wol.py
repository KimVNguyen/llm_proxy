"""Wake-on-LAN packet sender, ARP discovery, DB activity leases, and power orchestration."""

import asyncio
import contextlib
import ipaddress
import logging
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from llm_proxy import health as health_mod
from llm_proxy import model_sync as model_sync_mod
from llm_proxy import ssh as ssh_mod
from llm_proxy.config import Settings
from llm_proxy.models import (
    InstanceRecord,
    MacDiscoveryError,
    NodeBootTimeoutError,
    NodeLease,
    NodeRecord,
    compute_seconds_until_idle,
    normalize_mac,
    validate_broadcast_ip,
    validate_host_input,
)
from llm_proxy.protocols import DatabaseProtocol

logger = logging.getLogger(__name__)


def build_magic_packet(mac: str) -> bytes:
    """Construct a 102-byte Wake-on-LAN magic packet."""
    normalized = normalize_mac(mac)
    mac_bytes = bytes.fromhex(normalized.replace(":", ""))
    return b"\xff" * 6 + mac_bytes * 16


def parse_arp_table(arp_text: str) -> dict[str, str]:
    """Parse Linux /proc/net/arp content into an {ip: mac} dict."""
    mapping: dict[str, str] = {}
    for line in arp_text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        ip_str, _hw_type, flags, hw_addr = parts[0], parts[1], parts[2], parts[3]
        if flags == "0x0":
            continue
        try:
            mapping[ip_str] = normalize_mac(hw_addr)
        except ValueError:
            continue
    return mapping


def send_magic_packet(
    mac: str,
    broadcast_ip: str = "192.168.1.255",
    wol_port: int = 9,
) -> None:
    """Broadcast a Wake-on-LAN magic packet over UDP."""
    clean_broadcast_ip = validate_broadcast_ip(broadcast_ip)
    packet = build_magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (clean_broadcast_ip, wol_port))


class PowerManager:
    """Coordinates WoL wakeups, health polling, DB leases, and idle poweroff."""

    def __init__(
        self,
        db: DatabaseProtocol,
        http_client: Any,
        settings: Settings,
        *,
        ping_fn: Callable[[str, int], Awaitable[bool]] | None = None,
        ssh_port_fn: Callable[[str, int, float], Awaitable[bool]] | None = None,
        ssh_active_sessions_fn: Callable[[str], Awaitable[bool]] | None = None,
        ssh_poweroff_fn: Callable[[str], Awaitable[None]] | None = None,
        dns_resolve_fn: Callable[[str], Awaitable[str]] | None = None,
        send_wol_fn: Callable[[str, str, int], None] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        clock_fn: Callable[[], float] | None = None,
        arp_path: str = "/proc/net/arp",
    ) -> None:
        self.db = db
        self.http_client = http_client
        self.settings = settings
        self.ping_fn = ping_fn
        self.ssh_port_fn = ssh_port_fn
        self.ssh_active_sessions_fn = ssh_active_sessions_fn
        self.ssh_poweroff_fn = ssh_poweroff_fn
        self.dns_resolve_fn = dns_resolve_fn
        self.send_wol_fn = send_wol_fn
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.arp_path = arp_path
        self._wake_inflight: dict[str, asyncio.Task[None]] = {}

    async def _resolve_ipv4(self, host: str) -> str:
        try:
            return str(ipaddress.IPv4Address(host.strip()))
        except ValueError:
            pass
        if self.dns_resolve_fn is not None:
            return await self.dns_resolve_fn(host)
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, None, family=socket.AF_INET)
        if not infos:
            raise MacDiscoveryError(f"Could not resolve IPv4 address for {host!r}")
        return str(infos[0][4][0])

    def _read_arp_mapping(self) -> dict[str, str]:
        path = Path(self.arp_path)
        if not path.exists():
            return {}
        return parse_arp_table(path.read_text(encoding="utf-8", errors="replace"))

    async def resolve_mac_for_host(
        self,
        host: str,
        mac_override: str | None = None,
    ) -> str:
        """Resolve a host's MAC address using explicit override or ARP lookup."""
        if mac_override is not None:
            return normalize_mac(mac_override)

        ip_addr = await self._resolve_ipv4(host)
        arp = self._read_arp_mapping()
        if ip_addr in arp:
            return arp[ip_addr]

        await self.ping_host(ip_addr, timeout_seconds=1)
        arp = self._read_arp_mapping()
        if ip_addr in arp:
            return arp[ip_addr]

        raise MacDiscoveryError(f"No ARP entry found for {host} ({ip_addr})")

    async def check_ssh_port(
        self,
        host: str,
        port: int = 22,
        timeout_seconds: float = 1.0,
    ) -> bool:
        """Return True if TCP port 22 accepts connections without authenticating."""
        if self.ssh_port_fn is not None:
            return await self.ssh_port_fn(host, port, timeout_seconds)
        return await ssh_mod.check_ssh_port(host, port, timeout_seconds)

    async def check_llm_health(self, node: NodeRecord) -> bool:
        """Check whether the node's OpenAI-compatible server is responding."""
        return await health_mod.check_url_health(
            self.http_client, node.llm_base_url, node.health_path
        )

    async def check_instance_health(self, instance: InstanceRecord) -> bool:
        """Check whether a specific LLM instance endpoint is responding."""
        return await health_mod.check_instance_health(
            self.db, self.http_client, instance
        )

    async def fetch_instance_models_with_context(
        self,
        instance: InstanceRecord,
    ) -> tuple[list[str], dict[str, int]] | None:
        """Fetch model IDs and per-model context lengths from an instance API."""
        res = await model_sync_mod.fetch_instance_model_metadata(
            self.db, self.http_client, instance
        )
        return (res[0], res[1]) if res is not None else None

    async def fetch_instance_models(self, instance: InstanceRecord) -> list[str] | None:
        """Fetch available model IDs from an instance's /v1/models endpoint."""
        res = await self.fetch_instance_models_with_context(instance)
        return res[0] if res is not None else None

    async def sync_instance_models(
        self,
        *,
        instance_name: str | None = None,
    ) -> dict[str, list[str]]:
        """Sync /v1/models and context lengths for enabled instances into Postgres."""
        return await model_sync_mod.sync_instance_models(
            self.db, self.http_client, instance_name=instance_name
        )

    def _send_wol_packets(self, node: NodeRecord) -> None:
        wol_sender = self.send_wol_fn or send_magic_packet
        wol_sender(node.mac_address, node.broadcast_ip, node.wol_port)
        if self.send_wol_fn is None and node.broadcast_ip != "255.255.255.255":
            wol_sender(node.mac_address, "255.255.255.255", node.wol_port)

    async def _is_ready_for_health(
        self,
        node: NodeRecord,
        instance: InstanceRecord | None = None,
    ) -> bool:
        if (self.ssh_port_fn is not None or self.send_wol_fn is None) and not (
            await self.check_ssh_port(node.host)
        ):
            return False
        if instance is not None:
            return await self.check_instance_health(instance)
        if node.llm_base_url.strip():
            return await self.check_llm_health(node)
        instances = await self.db.list_instances(node_name=node.node_name)
        enabled = [i for i in instances if i.enabled]
        if not enabled:
            return True
        results = await asyncio.gather(
            *(self.check_instance_health(i) for i in enabled)
        )
        return any(results)

    async def _wake_once(
        self,
        node: NodeRecord,
        instance: InstanceRecord | None = None,
    ) -> None:
        if await self._is_ready_for_health(node, instance):
            await self.db.touch_node_activity(node.node_name)
            return

        sleep = self.sleep_fn or asyncio.sleep
        clock = self.clock_fn or time.monotonic
        deadline = clock() + float(self.settings.boot_timeout_seconds)

        self._send_wol_packets(node)
        last_wol_at = clock()

        while True:
            await sleep(2.0)
            if await self._is_ready_for_health(node, instance):
                await self.db.touch_node_activity(node.node_name)
                return
            now = clock()
            if now >= deadline:
                raise NodeBootTimeoutError(
                    f"Node {node.node_name!r} did not become healthy within "
                    f"{self.settings.boot_timeout_seconds}s"
                )
            if now - last_wol_at >= 5.0:
                self._send_wol_packets(node)
                last_wol_at = now

    async def ensure_node_awake(
        self,
        node: NodeRecord,
        *,
        instance: InstanceRecord | None = None,
    ) -> None:
        """Wake a sleeping node via WoL if needed and wait until healthy (single-flight)."""
        flight_key = (
            f"{node.node_name}:{instance.instance_name}" if instance else node.node_name
        )
        task = self._wake_inflight.get(flight_key)
        if task is None or task.done():
            task = asyncio.create_task(self._wake_once(node, instance))
            self._wake_inflight[flight_key] = task
        try:
            await asyncio.shield(task)
        finally:
            if self._wake_inflight.get(flight_key) is task and task.done():
                self._wake_inflight.pop(flight_key, None)

    @asynccontextmanager
    async def hold_lease(
        self,
        node_name: str,
        owner: str,
        request_id: int | None = None,
    ) -> AsyncIterator[NodeLease]:
        """Acquire a DB lease and keep refreshing it until the guarded operation exits."""
        lease = await self.db.acquire_lease(
            node_name=node_name,
            owner=owner,
            ttl_seconds=self.settings.lease_ttl_seconds,
            request_id=request_id,
        )
        sleep = self.sleep_fn or asyncio.sleep

        async def _heartbeat() -> None:
            nonlocal lease
            while True:
                await sleep(float(self.settings.lease_heartbeat_seconds))
                try:
                    refreshed = await self.db.refresh_lease(
                        lease.lease_id,
                        self.settings.lease_ttl_seconds,
                    )
                    if not refreshed:
                        logger.warning(
                            "Lease %s for %s expired or missing; reacquiring",
                            lease.lease_id,
                            node_name,
                        )
                        lease = await self.db.acquire_lease(
                            node_name=node_name,
                            owner=owner,
                            ttl_seconds=self.settings.lease_ttl_seconds,
                            request_id=request_id,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Error refreshing lease %s for %s; will retry",
                        lease.lease_id,
                        node_name,
                    )

        hb_task = asyncio.create_task(_heartbeat())
        try:
            yield lease
        finally:
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            await self.db.release_lease(lease.lease_id)

    async def ping_host(self, host: str, timeout_seconds: int = 2) -> bool:
        """Return True if the host responds to an ICMP ping."""
        clean_host = validate_host_input(host)
        if self.ping_fn is not None:
            return await self.ping_fn(clean_host, timeout_seconds)
        return await ssh_mod.ping_host(clean_host, timeout_seconds)

    async def poweroff_node(self, node: NodeRecord) -> None:
        """Power off a managed GPU node via passwordless SSH."""
        if self.ssh_poweroff_fn is not None:
            await self.ssh_poweroff_fn(node.host)
            return
        await ssh_mod.poweroff_node_ssh(self.settings, node)

    async def has_active_ssh_sessions(self, host: str) -> bool:
        """Return True if another established SSH (:22) connection exists (fail-safe True)."""
        if self.ssh_active_sessions_fn is not None:
            return await self.ssh_active_sessions_fn(host)
        if self.ssh_poweroff_fn is not None:
            return False
        return await ssh_mod.has_active_ssh_sessions(self.settings, host)

    async def check_and_poweroff_idle_nodes(self) -> list[str]:
        """Prune expired leases and power off eligible idle reachable nodes."""
        await self.db.prune_expired_leases()
        candidates = await self.db.get_idle_candidates()
        powered_off: list[str] = []
        for node in candidates:
            try:
                if await self.ping_host(node.host, 2):
                    if await self.has_active_ssh_sessions(node.host):
                        logger.info(
                            "Skipping idle poweroff for %s: active user/SSH/Antigravity session",
                            node.node_name,
                        )
                        await self.db.touch_node_activity(node.node_name)
                        continue
                    await self.db.prune_expired_leases()
                    if await self.db.count_active_leases(node.node_name) > 0:
                        logger.info(
                            "Skipping idle poweroff for %s: active lease acquired during check",
                            node.node_name,
                        )
                        continue
                    fresh_node = await self.db.get_node(node.node_name)
                    if fresh_node is None:
                        continue
                    if (
                        compute_seconds_until_idle(
                            0,
                            fresh_node.last_activity_at,
                            fresh_node.idle_seconds,
                        )
                        or 0.0
                    ) > 0.0:
                        logger.info(
                            "Skipping idle poweroff for %s: activity updated during check",
                            node.node_name,
                        )
                        continue
                    logger.info("Powering off idle node %s", fresh_node.node_name)
                    await self.poweroff_node(fresh_node)
                    powered_off.append(fresh_node.node_name)
            except Exception:
                logger.exception(
                    "Error during idle poweroff check for node %s", node.node_name
                )
        return powered_off

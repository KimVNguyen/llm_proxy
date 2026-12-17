"""HTTP health probe helpers for managed GPU nodes and child LLM instances."""

import asyncio
import logging
from typing import Any

import httpx

from llm_proxy.models import InstanceRecord, NodeRecord, SecretDecryptionError
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol

logger = logging.getLogger(__name__)


async def check_url_health(
    http_client: Any,
    base_url: str,
    health_path: str,
    *,
    api_key: str = "",
) -> bool:
    """Probe an upstream HTTP health path, returning True on 2xx responses."""
    if not base_url.strip():
        return False
    normalized_path = health_path if health_path.startswith("/") else f"/{health_path}"
    url = f"{base_url.rstrip('/')}{normalized_path}"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    try:
        resp = await http_client.get(url, headers=headers, timeout=2.0)
        return 200 <= resp.status_code < 300
    except httpx.HTTPError:
        return False


async def check_instance_health(
    db: DatabaseProtocol,
    http_client: Any,
    instance: InstanceRecord,
) -> bool:
    """Check whether a specific LLM instance endpoint is responding."""
    api_key = ""
    if instance.has_api_key:
        try:
            api_key = await db.get_instance_api_key(instance.instance_name)
        except SecretDecryptionError:
            logger.error(
                "Skipping health check for instance %s due to API key decryption failure",
                instance.instance_name,
            )
            return False
    return await check_url_health(
        http_client,
        instance.llm_base_url,
        instance.health_path,
        api_key=api_key,
    )


async def check_node_or_instances_health(
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    node: NodeRecord,
) -> bool:
    """Probe a node directly or across its enabled child instances in parallel for 1:N nodes."""
    if node.llm_base_url.strip():
        return await power_manager.check_llm_health(node)
    child_instances = await db.list_instances(node.node_name)
    enabled = [inst for inst in child_instances if inst.enabled]
    if not enabled:
        return False
    results = await asyncio.gather(
        *(power_manager.check_instance_health(inst) for inst in enabled)
    )
    return any(results)

"""Upstream /v1/models discovery and context-length metadata synchronization."""

import asyncio
import logging
from typing import Any

import httpx

from llm_proxy.models import (
    InstanceRecord,
    SecretDecryptionError,
    normalize_instance_model_catalog,
)
from llm_proxy.protocols import DatabaseProtocol

logger = logging.getLogger(__name__)


async def fetch_instance_model_metadata(
    db: DatabaseProtocol,
    http_client: Any,
    instance: InstanceRecord,
) -> tuple[list[str], dict[str, int], dict[str, str]] | None:
    """Fetch sanitized model IDs, context lengths, and private upstream ID map."""
    if not instance.llm_base_url.strip():
        return None
    base = instance.llm_base_url.rstrip("/")
    url = f"{base}/v1/models"
    api_key = ""
    if instance.has_api_key:
        try:
            api_key = await db.get_instance_api_key(instance.instance_name)
        except SecretDecryptionError:
            logger.error(
                "Skipping model sync for instance %s due to API key decryption failure",
                instance.instance_name,
            )
            return None
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    try:
        resp = await http_client.get(url, headers=headers, timeout=3.0)
        if resp.status_code != 200:
            return None
        payload = resp.json()
    except (httpx.HTTPError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return None

    raw_models: list[str] = []
    raw_ctx_map: dict[str, int] = {}
    for item in payload["data"]:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        raw_mid = str(item["id"]).strip()
        if not raw_mid:
            continue
        raw_models.append(raw_mid)
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        raw_ctx = (
            item.get("max_model_len")
            or item.get("context_length")
            or item.get("n_ctx")
            or meta.get("n_ctx_train")
        )
        if isinstance(raw_ctx, int) and raw_ctx > 0:
            raw_ctx_map[raw_mid] = raw_ctx

    models, ctx_map, upstream_map = normalize_instance_model_catalog(
        raw_models, raw_ctx_map
    )

    missing = [m for m in models if m not in ctx_map]
    if missing:
        try:
            props_resp = await http_client.get(
                f"{base}/props", headers=headers, timeout=1.5
            )
            if props_resp.status_code == 200:
                props = props_resp.json()
                dgs = (
                    props.get("default_generation_settings")
                    if isinstance(props, dict)
                    else None
                )
                n_ctx = dgs.get("n_ctx") if isinstance(dgs, dict) else None
                if isinstance(n_ctx, int) and n_ctx > 0:
                    for mid in missing:
                        ctx_map[mid] = n_ctx
                    missing = []
        except (httpx.HTTPError, ValueError, TypeError):
            pass

    if missing:

        async def _probe_ollama_show(mid: str) -> tuple[str, int | None, int | None]:
            try:
                show_resp = await http_client.post(
                    f"{base}/api/show",
                    headers=headers,
                    json={"name": upstream_map.get(mid, mid)},
                    timeout=1.5,
                )
                if show_resp.status_code != 200:
                    return mid, show_resp.status_code, None
                show_data = show_resp.json()
                info = (
                    show_data.get("model_info") if isinstance(show_data, dict) else None
                )
                if isinstance(info, dict):
                    for k, v in info.items():
                        if (
                            str(k).endswith(".context_length")
                            and isinstance(v, int)
                            and v > 0
                        ):
                            return mid, 200, v
                return mid, 200, None
            except (httpx.HTTPError, ValueError, TypeError):
                return mid, None, None

        probe_targets = missing[:12]
        first_mid, first_status, first_ctx = await _probe_ollama_show(probe_targets[0])
        if first_status == 200:
            if first_ctx is not None:
                ctx_map[first_mid] = first_ctx
            if len(probe_targets) > 1:
                rest = await asyncio.gather(
                    *(_probe_ollama_show(mid) for mid in probe_targets[1:])
                )
                for mid, status_code, ctx_len in rest:
                    if status_code == 200 and ctx_len is not None:
                        ctx_map[mid] = ctx_len

    return models, ctx_map, upstream_map


async def sync_instance_models(
    db: DatabaseProtocol,
    http_client: Any,
    *,
    instance_name: str | None = None,
) -> dict[str, list[str]]:
    """Sync /v1/models and context lengths for enabled instances into Postgres."""
    if instance_name is not None:
        inst = await db.get_instance(instance_name)
        instances = [inst] if inst is not None else []
    else:
        instances = [i for i in await db.list_instances() if i.enabled]
    if not instances:
        return {}
    results = await asyncio.gather(
        *(fetch_instance_model_metadata(db, http_client, i) for i in instances)
    )
    synced: dict[str, list[str]] = {}
    for inst, res in zip(instances, results, strict=True):
        if res is not None:
            models, ctx_map, upstream_map = res
            await db.set_instance_models(
                inst.instance_name,
                models,
                ctx_map,
                model_upstream_ids=upstream_map,
            )
            synced[inst.instance_name] = models
    return synced

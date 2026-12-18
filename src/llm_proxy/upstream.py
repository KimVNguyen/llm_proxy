"""Shared upstream target resolution and SSE framing/parsing helpers."""

import json
from dataclasses import dataclass
from typing import Any

from llm_proxy.models import InstanceRecord, NodeRecord, sanitize_model_name
from llm_proxy.protocols import DatabaseProtocol


@dataclass(frozen=True)
class UpstreamTarget:
    """Resolved upstream URL, optional Bearer auth header, and clean/raw model IDs."""

    target_url: str
    auth_header: str | None
    clean_model: str
    upstream_model: str


async def resolve_upstream_target(
    db: DatabaseProtocol,
    node: NodeRecord,
    instance: InstanceRecord | None,
    path: str,
    *,
    model: str = "",
    query: str = "",
) -> UpstreamTarget:
    """Resolve upstream URL, decrypted API key header, and model ID mapping."""
    normalized_path = path if path.startswith("/") else f"/{path}"
    base_url = instance.llm_base_url if instance is not None else node.llm_base_url
    target_url = f"{base_url.rstrip('/')}{normalized_path}"
    if query:
        target_url = f"{target_url}?{query}"

    auth_header: str | None = None
    clean_model = sanitize_model_name(model)
    upstream_model = clean_model
    get_meta = getattr(db, "get_instance_dispatch_meta", None)
    if (
        instance is not None
        and get_meta is not None
        and (instance.has_api_key or clean_model)
    ):
        upstream_key, mapped_model = await get_meta(instance.instance_name, clean_model)
        if instance.has_api_key and upstream_key:
            auth_header = f"Bearer {upstream_key}"
        if clean_model and mapped_model:
            upstream_model = mapped_model
    else:
        if instance is not None and instance.has_api_key:
            upstream_key = await db.get_instance_api_key(instance.instance_name)
            if upstream_key:
                auth_header = f"Bearer {upstream_key}"

        if (
            instance is not None
            and clean_model
            and hasattr(db, "get_instance_upstream_model_id")
        ):
            upstream_model = await db.get_instance_upstream_model_id(
                instance.instance_name,
                clean_model,
            )

    return UpstreamTarget(
        target_url=target_url,
        auth_header=auth_header,
        clean_model=clean_model,
        upstream_model=upstream_model,
    )


def format_sse_event(event: str, data: dict[str, Any]) -> bytes:
    """Encode a named Server-Sent Event frame with JSON payload."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def parse_sse_data_line(raw_line: str) -> dict[str, Any] | None:
    """Parse an SSE `data:` line into a JSON dict, returning None for non-JSON/[DONE]."""
    line = raw_line.rstrip("\r\n")
    if not line.startswith("data:"):
        return None
    payload_str = line[5:].strip()
    if not payload_str or payload_str == "[DONE]":
        return None
    try:
        event = json.loads(payload_str)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None

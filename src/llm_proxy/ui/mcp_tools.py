"""OpenAI tool-schema adapter, streaming tool-call accumulator, and MCP execution helpers."""

import json
from typing import Any

import httpx

from llm_proxy.config import Settings
from llm_proxy.mcp_client import McpClientError, call_mcp_tool, is_tool_allowed
from llm_proxy.models import McpServerRecord, sanitize_error_text
from llm_proxy.protocols import DatabaseProtocol

_MAX_TRACE_PREVIEW_CHARS = 500


async def build_openai_tools_for_servers(
    db: DatabaseProtocol,
    server_names: list[str],
) -> tuple[list[dict[str, Any]], dict[str, tuple[McpServerRecord, str, str]]]:
    """Build OpenAI function-calling tool schemas for selected enabled MCP servers."""
    tools: list[dict[str, Any]] = []
    registry: dict[str, tuple[McpServerRecord, str, str]] = {}
    seen_servers: set[str] = set()

    for raw_name in server_names:
        name = raw_name.strip().lower()
        if not name or name in seen_servers:
            continue
        seen_servers.add(name)

        server = await db.get_mcp_server(name)
        if server is None or not server.enabled:
            continue
        api_key = await db.get_mcp_server_api_key(server.server_name)

        for tool in server.cached_tools:
            tool_name = str(tool.get("name", "")).strip()
            if not tool_name or not is_tool_allowed(server, tool_name):
                continue
            namespaced = f"{server.server_name}__{tool_name}"
            schema = tool.get("inputSchema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": namespaced,
                        "description": str(tool.get("description", "")),
                        "parameters": schema,
                    },
                }
            )
            registry[namespaced] = (server, tool_name, api_key)

    return tools, registry


class ToolCallAccumulator:
    """Accumulates streamed OpenAI delta.tool_calls chunks into complete tool calls."""

    def __init__(self) -> None:
        self._calls: dict[int, dict[str, Any]] = {}

    def feed_delta(self, raw_tool_calls: Any) -> None:
        """Merge incremental tool_call delta objects keyed by index."""
        if not isinstance(raw_tool_calls, list):
            return
        for item in raw_tool_calls:
            if not isinstance(item, dict):
                continue
            idx = int(item.get("index", 0))
            entry = self._calls.setdefault(
                idx,
                {
                    "id": f"call_{idx}",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                },
            )
            if isinstance(item.get("id"), str) and item["id"]:
                entry["id"] = item["id"]
            fn = item.get("function")
            if isinstance(fn, dict):
                if isinstance(fn.get("name"), str):
                    entry["function"]["name"] += fn["name"]
                if isinstance(fn.get("arguments"), str):
                    entry["function"]["arguments"] += fn["arguments"]

    def finalize(self) -> list[dict[str, Any]]:
        """Return accumulated tool calls ordered by stream index."""
        return [self._calls[idx] for idx in sorted(self._calls) if self._calls[idx]["function"]["name"]]


async def execute_tool_calls(
    tool_calls: list[dict[str, Any]],
    registry: dict[str, tuple[McpServerRecord, str, str]],
    *,
    http_client: httpx.AsyncClient,
    settings: Settings,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Execute tool calls via MCP and return OpenAI tool messages plus UI trace entries."""
    tool_messages: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []

    for call in tool_calls:
        call_id = str(call.get("id", "call_0"))
        fn = call.get("function", {})
        namespaced = str(fn.get("name", ""))
        raw_args = str(fn.get("arguments", "") or "{}")

        target = registry.get(namespaced)
        if target is None:
            err_text = f"Tool '{namespaced}' is not allowed or not registered."
            tool_messages.append({"role": "tool", "tool_call_id": call_id, "content": err_text})
            traces.append(
                {
                    "id": call_id,
                    "name": namespaced,
                    "status": "denied",
                    "output": err_text,
                }
            )
            continue

        try:
            parsed_args = json.loads(raw_args) if raw_args.strip() else {}
            if not isinstance(parsed_args, dict):
                raise TypeError("Tool arguments must be a JSON object")
        except (ValueError, TypeError):
            err_text = f"Invalid JSON arguments for tool '{namespaced}'."
            tool_messages.append({"role": "tool", "tool_call_id": call_id, "content": err_text})
            traces.append(
                {
                    "id": call_id,
                    "name": namespaced,
                    "status": "error",
                    "output": err_text,
                }
            )
            continue

        server, tool_name, api_key = target
        try:
            output = await call_mcp_tool(
                server,
                tool_name=tool_name,
                arguments=parsed_args,
                api_key=api_key,
                http_client=http_client,
                timeout_seconds=settings.mcp_tool_timeout_seconds,
                allow_stdio=settings.mcp_allow_stdio,
            )
            status_val = "ok"
        except McpClientError as exc:
            output = sanitize_error_text(str(exc)) or "Tool execution failed."
            status_val = "error"

        tool_messages.append({"role": "tool", "tool_call_id": call_id, "content": output})
        traces.append(
            {
                "id": call_id,
                "name": namespaced,
                "status": status_val,
                "output": output[:_MAX_TRACE_PREVIEW_CHARS],
            }
        )

    return tool_messages, traces

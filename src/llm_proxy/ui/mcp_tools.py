"""OpenAI tool-schema adapter, streaming tool-call accumulator, and MCP execution helpers."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from llm_proxy.config import Settings
from llm_proxy.mcp_client import McpClientError, call_mcp_tool, is_tool_allowed
from llm_proxy.models import McpServerRecord, sanitize_error_text
from llm_proxy.protocols import DatabaseProtocol

_MAX_TRACE_PREVIEW_CHARS = 500
_APPROVAL_REQUIRED_TOOLS = frozenset(
    {"patch_file", "write_file", "run_command", "patch_notebook_source"}
)
_READ_ONLY_BUILTIN_TOOLS = frozenset(
    {
        "list_files",
        "grep_search",
        "read_file",
        "web_search",
        "fetch_url",
        "search_notebook",
        "list_notebook_sources",
        "read_notebook_source",
        "list_notebook_notes",
        "read_notebook_note",
    }
)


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


async def _execute_single_tool_call(
    call: dict[str, Any],
    registry: dict[str, tuple[McpServerRecord, str, str]],
    *,
    http_client: httpx.AsyncClient,
    settings: Settings,
    builtin_map: dict[str, Callable[[dict[str, Any]], Awaitable[str]]],
    approval_fn: Callable[[str, dict[str, Any]], Awaitable[bool | tuple[bool, str]]] | None,
    prevalidate_fn: Callable[[str, dict[str, Any]], Awaitable[str | None]] | None,
    on_tool_start: Callable[[str], Awaitable[None]] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    call_id = str(call.get("id", "call_0"))
    fn = call.get("function", {})
    namespaced = str(fn.get("name", ""))
    raw_args = str(fn.get("arguments", "") or "{}")

    builtin_fn = builtin_map.get(namespaced)
    target = registry.get(namespaced)
    if builtin_fn is None and target is None:
        err_text = f"Tool '{namespaced}' is not allowed or not registered."
        return (
            {"role": "tool", "tool_call_id": call_id, "content": err_text},
            {"id": call_id, "name": namespaced, "status": "denied", "output": err_text},
        )

    try:
        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
        if not isinstance(parsed_args, dict):
            raise TypeError("Tool arguments must be a JSON object")
    except (ValueError, TypeError):
        err_text = f"Invalid JSON arguments for tool '{namespaced}'."
        return (
            {"role": "tool", "tool_call_id": call_id, "content": err_text},
            {"id": call_id, "name": namespaced, "status": "error", "output": err_text},
        )

    if builtin_fn is not None:
        if prevalidate_fn is not None and namespaced in _APPROVAL_REQUIRED_TOOLS:
            pre_err = await prevalidate_fn(namespaced, parsed_args)
            if pre_err:
                clean_pre_err = sanitize_error_text(pre_err) or "Tool validation failed."
                return (
                    {"role": "tool", "tool_call_id": call_id, "content": clean_pre_err},
                    {
                        "id": call_id,
                        "name": namespaced,
                        "status": "error",
                        "output": clean_pre_err,
                    },
                )
        if approval_fn is not None and namespaced in _APPROVAL_REQUIRED_TOOLS:
            approval_res = await approval_fn(namespaced, parsed_args)
            if isinstance(approval_res, tuple):
                approved, feedback = approval_res
            else:
                approved, feedback = bool(approval_res), ""
            if not approved:
                if feedback.strip():
                    denied_text = (
                        f"User requested changes / feedback on '{namespaced}' (not applied yet): "
                        f"{feedback.strip()}\nRevise your response or propose an updated "
                        f"'{namespaced}' call addressing this feedback."
                    )
                    trace_status = "feedback"
                else:
                    denied_text = f"Tool execution '{namespaced}' was denied by user."
                    trace_status = "denied"
                return (
                    {"role": "tool", "tool_call_id": call_id, "content": denied_text},
                    {
                        "id": call_id,
                        "name": namespaced,
                        "status": trace_status,
                        "output": denied_text,
                    },
                )
        if on_tool_start is not None:
            await on_tool_start(namespaced)
        try:
            output = await builtin_fn(parsed_args)
            status_val = "ok"
        except (ValueError, TypeError, TimeoutError, httpx.HTTPError, OSError) as exc:
            output = sanitize_error_text(str(exc)) or "Tool execution failed."
            status_val = "error"
    else:
        assert target is not None
        server, tool_name, api_key = target
        if on_tool_start is not None:
            await on_tool_start(namespaced)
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

    return (
        {"role": "tool", "tool_call_id": call_id, "content": output},
        {
            "id": call_id,
            "name": namespaced,
            "status": status_val,
            "output": output[:_MAX_TRACE_PREVIEW_CHARS],
        },
    )


async def execute_tool_calls(
    tool_calls: list[dict[str, Any]],
    registry: dict[str, tuple[McpServerRecord, str, str]],
    *,
    http_client: httpx.AsyncClient,
    settings: Settings,
    builtin_handlers: dict[str, Callable[[dict[str, Any]], Awaitable[str]]] | None = None,
    approval_fn: Callable[[str, dict[str, Any]], Awaitable[bool | tuple[bool, str]]] | None = None,
    prevalidate_fn: Callable[[str, dict[str, Any]], Awaitable[str | None]] | None = None,
    on_tool_start: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Execute tool calls concurrently across contiguous read-only built-ins and return FIFO results."""
    tool_messages: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    builtin_map = builtin_handlers or {}

    def _is_parallel_read(call: dict[str, Any]) -> bool:
        fn = call.get("function", {})
        name = str(fn.get("name", ""))
        return (
            name in _READ_ONLY_BUILTIN_TOOLS
            and name in builtin_map
            and name not in _APPROVAL_REQUIRED_TOOLS
        )

    idx = 0
    total = len(tool_calls)
    while idx < total:
        if _is_parallel_read(tool_calls[idx]):
            end_idx = idx + 1
            while end_idx < total and _is_parallel_read(tool_calls[end_idx]):
                end_idx += 1
            batch = tool_calls[idx:end_idx]
            if len(batch) > 1:
                results = await asyncio.gather(
                    *(
                        _execute_single_tool_call(
                            c,
                            registry,
                            http_client=http_client,
                            settings=settings,
                            builtin_map=builtin_map,
                            approval_fn=approval_fn,
                            prevalidate_fn=prevalidate_fn,
                            on_tool_start=on_tool_start,
                        )
                        for c in batch
                    )
                )
                for msg_item, trace_item in results:
                    tool_messages.append(msg_item)
                    traces.append(trace_item)
                idx = end_idx
                continue

        msg_item, trace_item = await _execute_single_tool_call(
            tool_calls[idx],
            registry,
            http_client=http_client,
            settings=settings,
            builtin_map=builtin_map,
            approval_fn=approval_fn,
            prevalidate_fn=prevalidate_fn,
            on_tool_start=on_tool_start,
        )
        tool_messages.append(msg_item)
        traces.append(trace_item)
        idx += 1

    return tool_messages, traces

"""OpenAI tool-schema adapter, streaming tool-call accumulator, and MCP execution helpers."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from llm_proxy.config import Settings
from llm_proxy.mcp_client import McpClientError, call_mcp_tool, is_tool_allowed
from llm_proxy.models import McpServerRecord, sanitize_error_text
from llm_proxy.protocols import DatabaseProtocol

_MAX_TRACE_PREVIEW_CHARS = 500
_APPROVAL_REQUIRED_TOOLS = frozenset(
    {
        "patch_file",
        "write_file",
        "delete_file",
        "move_file",
        "run_command",
        "patch_notebook_source",
    }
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
    unique_names: list[str] = []
    seen_servers: set[str] = set()

    for raw_name in server_names:
        name = raw_name.strip().lower()
        if name and name not in seen_servers:
            seen_servers.add(name)
            unique_names.append(name)

    if not unique_names:
        return tools, registry

    server_records = await asyncio.gather(
        *(db.get_mcp_server(name) for name in unique_names)
    )
    enabled_servers = [s for s in server_records if s is not None and s.enabled]
    if not enabled_servers:
        return tools, registry

    async def _get_key_if_configured(srv: McpServerRecord) -> str:
        if not srv.has_api_key:
            return ""
        return await db.get_mcp_server_api_key(srv.server_name)

    api_keys = await asyncio.gather(
        *(_get_key_if_configured(srv) for srv in enabled_servers)
    )

    for server, api_key in zip(enabled_servers, api_keys, strict=True):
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


_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def repair_tool_json_arguments(raw: str) -> str:
    """Repair common minor LLM JSON syntax flaws in tool-call arguments.

    Handles empty strings, markdown code fences, trailing commas before ``}``/``]``,
    and unclosed outer braces/brackets while leaving already-valid JSON untouched.
    """
    text = raw.strip()
    if not text:
        return "{}"
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return text
    except ValueError:
        pass

    # Strip surrounding markdown code fences (e.g. ```json ... ```).
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    # Trim any stray leading prose before the first '{'.
    first_brace = text.find("{")
    if first_brace > 0:
        text = text[first_brace:]

    # Remove trailing commas before closing delimiters.
    candidate = _TRAILING_COMMA_RE.sub(r"\1", text)
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return json.dumps(parsed)
    except ValueError:
        pass

    # Attempt to close unclosed outer braces/brackets.
    open_braces = candidate.count("{") - candidate.count("}")
    open_brackets = candidate.count("[") - candidate.count("]")
    if open_braces > 0 or open_brackets > 0:
        closed = candidate + ("]" * max(0, open_brackets)) + ("}" * max(0, open_braces))
        closed = _TRAILING_COMMA_RE.sub(r"\1", closed)
        try:
            parsed = json.loads(closed)
            if isinstance(parsed, dict):
                return json.dumps(parsed)
        except ValueError:
            pass

    return raw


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
        """Return accumulated tool calls ordered by stream index with repaired JSON args."""
        out: list[dict[str, Any]] = []
        for idx in sorted(self._calls):
            call = self._calls[idx]
            if not call["function"]["name"]:
                continue
            repaired_args = repair_tool_json_arguments(
                str(call["function"].get("arguments", ""))
            )
            out.append(
                {
                    **call,
                    "function": {
                        **call["function"],
                        "arguments": repaired_args,
                    },
                }
            )
        return out


_INLINE_TOOL_CALL_RE = re.compile(r"<tool_call>\s*([\s\S]*?)\s*</tool_call>")
_XML_FUNCTION_RE = re.compile(
    r"<function=([^>\s]+)>\s*([\s\S]*?)\s*</function>"
)
_XML_PARAM_RE = re.compile(
    r"<parameter=([^>\s]+)>\s*([\s\S]*?)\s*</parameter>"
)


def _coerce_xml_param_value(raw: str) -> Any:
    """Coerce an XML parameter string into JSON types when unambiguous, else keep str."""
    stripped = raw.strip()
    if not stripped:
        return ""
    if stripped in {"true", "false", "null"} or stripped[0] in '{["-0123456789':
        try:
            return json.loads(stripped)
        except ValueError:
            pass
    return stripped


def parse_inline_tool_calls(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract Qwen XML or JSON ``<tool_call>...</tool_call>`` blocks from assistant text.

    Returns ``(cleaned_text, openai_tool_calls)`` where ``cleaned_text`` has all
    successfully parsed ``<tool_call>`` blocks stripped so raw XML/JSON is not
    persisted or shown to the user.
    """
    if "<tool_call" not in text:
        return text, []

    calls: list[dict[str, Any]] = []
    matched_spans: list[tuple[int, int]] = []

    for block_match in _INLINE_TOOL_CALL_RE.finditer(text):
        inner = block_match.group(1).strip()
        if not inner:
            continue
        block_calls: list[dict[str, Any]] = []

        # 1) Qwen3/4 XML format: <function=name><parameter=k>v</parameter></function>
        fn_matches = list(_XML_FUNCTION_RE.finditer(inner))
        if fn_matches:
            for fn_match in fn_matches:
                fn_name = fn_match.group(1).strip().strip("\"'")
                if not fn_name:
                    continue
                body = fn_match.group(2)
                args_dict: dict[str, Any] = {}
                for param_match in _XML_PARAM_RE.finditer(body):
                    param_name = param_match.group(1).strip().strip("\"'")
                    if param_name:
                        args_dict[param_name] = _coerce_xml_param_value(
                            param_match.group(2)
                        )
                block_calls.append(
                    {
                        "id": f"call_inline_{len(calls) + len(block_calls)}",
                        "type": "function",
                        "function": {
                            "name": fn_name,
                            "arguments": json.dumps(args_dict),
                        },
                    }
                )
        else:
            # 2) JSON format: {"name": "...", "arguments": {...}}
            repaired = repair_tool_json_arguments(inner)
            try:
                parsed = json.loads(repaired)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("name"), str):
                fn_name = parsed["name"].strip()
                raw_args = parsed.get("arguments", {})
                if isinstance(raw_args, dict):
                    args_str = json.dumps(raw_args)
                elif isinstance(raw_args, str):
                    args_str = repair_tool_json_arguments(raw_args)
                else:
                    args_str = "{}"
                if fn_name:
                    block_calls.append(
                        {
                            "id": f"call_inline_{len(calls)}",
                            "type": "function",
                            "function": {
                                "name": fn_name,
                                "arguments": args_str,
                            },
                        }
                    )

        if block_calls:
            calls.extend(block_calls)
            matched_spans.append((block_match.start(), block_match.end()))

    if not matched_spans:
        return text, []

    pieces: list[str] = []
    cursor = 0
    for start, end in matched_spans:
        pieces.append(text[cursor:start])
        cursor = end
    pieces.append(text[cursor:])
    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(pieces)).strip()
    return cleaned, calls


async def _execute_single_tool_call(
    call: dict[str, Any],
    registry: dict[str, tuple[McpServerRecord, str, str]],
    *,
    http_client: httpx.AsyncClient,
    settings: Settings,
    builtin_map: dict[str, Callable[[dict[str, Any]], Awaitable[str]]],
    approval_fn: Callable[[str, dict[str, Any]], Awaitable[bool | tuple[bool, str]]]
    | None,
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
                clean_pre_err = (
                    sanitize_error_text(pre_err) or "Tool validation failed."
                )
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
    builtin_handlers: dict[str, Callable[[dict[str, Any]], Awaitable[str]]]
    | None = None,
    approval_fn: Callable[[str, dict[str, Any]], Awaitable[bool | tuple[bool, str]]]
    | None = None,
    prevalidate_fn: Callable[[str, dict[str, Any]], Awaitable[str | None]]
    | None = None,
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

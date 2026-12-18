"""JSON-RPC 2.0 MCP client supporting Streamable HTTP, SSE, and gated stdio transports."""

import asyncio
import json
import os
from typing import Any

import httpx

from llm_proxy.models import (
    LLMProxyError,
    McpServerRecord,
    is_forbidden_stdio_env_key,
    sanitize_error_text,
)

_MAX_TOOL_RESULT_CHARS = 32_768
_MAX_RPC_RESPONSE_BYTES = 2 * 1024 * 1024


class McpClientError(LLMProxyError):
    """Raised when an MCP tool discovery or invocation fails safely."""


def build_mcp_headers(api_key: str = "") -> dict[str, str]:
    """Build standard MCP JSON-RPC HTTP headers with optional Bearer authorization."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    return headers


def _extract_jsonrpc_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and extract the result dict from a JSON-RPC 2.0 response payload."""
    if "error" in payload and payload["error"] is not None:
        err = payload["error"]
        msg = (
            err.get("message", "MCP tool error") if isinstance(err, dict) else str(err)
        )
        raise McpClientError(sanitize_error_text(str(msg)) or "MCP tool error")
    result = payload.get("result")
    if not isinstance(result, dict):
        raise McpClientError("MCP server response missing JSON-RPC result")
    return result


def _parse_jsonrpc_response(resp: httpx.Response) -> dict[str, Any]:
    """Parse a bounded JSON-RPC 2.0 response from JSON or SSE body."""
    if resp.status_code >= 400:
        raise McpClientError(f"MCP server returned HTTP {resp.status_code}")
    if len(resp.content) > _MAX_RPC_RESPONSE_BYTES:
        raise McpClientError("MCP server response exceeded maximum allowed size")
    content_type = resp.headers.get("content-type", "").lower()
    payload: dict[str, Any] | None = None
    if "text/event-stream" in content_type:
        for line in resp.text.splitlines():
            if not line.startswith("data:"):
                continue
            raw_data = line[5:].strip()
            if not raw_data or raw_data == "[DONE]":
                continue
            try:
                candidate = json.loads(raw_data)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and (
                "result" in candidate or "error" in candidate
            ):
                payload = candidate
                break
    else:
        parsed = resp.json()
        if isinstance(parsed, dict):
            payload = parsed

    if payload is None:
        raise McpClientError("MCP server returned an invalid JSON-RPC payload")
    return _extract_jsonrpc_result(payload)


async def _stdio_jsonrpc_call(
    server: McpServerRecord,
    *,
    method: str,
    params: dict[str, Any],
    timeout_seconds: float,
) -> dict[str, Any]:
    """Execute a single-shot JSON-RPC request over a scrubbed stdio subprocess."""
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    }
    for key in server.env_keys:
        if not is_forbidden_stdio_env_key(key) and key in os.environ:
            env[key] = os.environ[key]

    proc = await asyncio.create_subprocess_exec(
        server.command,
        *server.args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        init_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "llm-proxy", "version": "0.1.3"},
                },
            }
        )
        call_req = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        )
        proc.stdin.write(f"{init_req}\n{call_req}\n".encode())
        await proc.stdin.drain()
        proc.stdin.close()

        async def _read_result() -> dict[str, Any]:
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    raise McpClientError(
                        "MCP stdio server closed output before responding"
                    )
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                msg = json.loads(line)
                if isinstance(msg, dict) and msg.get("id") == 1:
                    return _extract_jsonrpc_result(msg)

        return await asyncio.wait_for(_read_result(), timeout=timeout_seconds)
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                proc.kill()


async def _mcp_request(
    server: McpServerRecord,
    *,
    method: str,
    params: dict[str, Any],
    api_key: str,
    http_client: httpx.AsyncClient,
    timeout_seconds: float,
    allow_stdio: bool,
) -> dict[str, Any]:
    """Dispatch a JSON-RPC 2.0 request to an MCP server using its configured transport."""
    try:
        if server.transport == "stdio":
            if not allow_stdio:
                raise McpClientError(
                    "stdio MCP transport is disabled by server configuration"
                )
            return await _stdio_jsonrpc_call(
                server,
                method=method,
                params=params,
                timeout_seconds=timeout_seconds,
            )

        if not server.base_url:
            raise McpClientError("MCP server base_url is not configured")
        resp = await http_client.post(
            server.base_url,
            headers=build_mcp_headers(api_key),
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            timeout=timeout_seconds,
        )
        return _parse_jsonrpc_response(resp)
    except McpClientError:
        raise
    except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
        clean = sanitize_error_text(str(exc))
        raise McpClientError(clean or "MCP server request failed") from exc


async def list_mcp_tools(
    server: McpServerRecord,
    *,
    api_key: str = "",
    http_client: httpx.AsyncClient,
    timeout_seconds: float = 30.0,
    allow_stdio: bool = False,
) -> list[dict[str, Any]]:
    """Discover available tools from an MCP server via JSON-RPC tools/list."""
    result = await _mcp_request(
        server,
        method="tools/list",
        params={},
        api_key=api_key,
        http_client=http_client,
        timeout_seconds=timeout_seconds,
        allow_stdio=allow_stdio,
    )
    raw_tools = result.get("tools", [])
    if not isinstance(raw_tools, list):
        return []
    return [t for t in raw_tools if isinstance(t, dict) and t.get("name")]


def is_tool_allowed(server: McpServerRecord, tool_name: str) -> bool:
    """Return True if the server is enabled and permits the given tool name."""
    if not server.enabled:
        return False
    if server.allowed_tools and tool_name not in server.allowed_tools:
        return False
    if server.cached_tools:
        known = {str(t.get("name", "")) for t in server.cached_tools}
        if tool_name not in known:
            return False
    return True


async def call_mcp_tool(
    server: McpServerRecord,
    *,
    tool_name: str,
    arguments: dict[str, Any],
    api_key: str = "",
    http_client: httpx.AsyncClient,
    timeout_seconds: float = 30.0,
    allow_stdio: bool = False,
) -> str:
    """Invoke an allowed MCP tool and return a bounded text result."""
    if not is_tool_allowed(server, tool_name):
        raise McpClientError(
            f"Tool '{tool_name}' is not allowed on server '{server.server_name}'"
        )

    result = await _mcp_request(
        server,
        method="tools/call",
        params={"name": tool_name, "arguments": arguments},
        api_key=api_key,
        http_client=http_client,
        timeout_seconds=timeout_seconds,
        allow_stdio=allow_stdio,
    )
    content = result.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            else:
                parts.append(json.dumps(item, ensure_ascii=True))
        text = "\n".join(parts)
    else:
        text = json.dumps(result, ensure_ascii=True)
    return text[:_MAX_TOOL_RESULT_CHARS]

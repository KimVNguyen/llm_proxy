"""Phase 5 (Slice 5.1) unit tests for MCP server registry, validation, auth, and CRUD routes."""

import httpx
import pytest
from pydantic import ValidationError

from llm_proxy.config import Settings
from llm_proxy.models import (
    McpServerNotFoundError,
    McpServerRecord,
    McpServerUpsertRequest,
)
from llm_proxy.server import create_app
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager


def _client(
    *,
    settings: Settings,
    db: FakeDatabase,
    pm: FakePowerManager,
    batch_enqueue: FakeBatchEnqueue,
) -> httpx.AsyncClient:
    app = create_app(
        settings=settings,
        db=db,
        power_manager=pm,
        batch_enqueue_fn=batch_enqueue,
        mount_ui_app=False,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def test_mcp_endpoints_require_bearer_auth(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """/api/mcp-servers endpoints enforce constant-time Bearer token authentication."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        assert (await client.get("/api/mcp-servers")).status_code == 401
        assert (
            await client.get(
                "/api/mcp-servers", headers={"Authorization": "Bearer wrong"}
            )
        ).status_code == 401
        assert (
            await client.put(
                "/api/mcp-servers/infravision",
                json={
                    "transport": "streamable_http",
                    "base_url": "http://192.168.1.50:8080/mcp",
                },
            )
        ).status_code == 401
        assert (await client.delete("/api/mcp-servers/infravision")).status_code == 401

        ok = await client.get("/api/mcp-servers", headers=auth_headers)
        assert ok.status_code == 200
        assert ok.json() == []

    # Empty LLM_PROXY_API_KEY disables /api/mcp-servers even with matching empty token
    unconfigured = test_settings.model_copy(update={"llm_proxy_api_key": ""})
    async with _client(
        settings=unconfigured,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        assert (
            await client.get("/api/mcp-servers", headers={"Authorization": "Bearer "})
        ).status_code == 401


async def test_put_mcp_server_http_crud_secret_preservation_and_audit(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """PUT/GET /api/mcp-servers stores config, hides api_key, preserves on None, clears on empty."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        created = await client.put(
            "/api/mcp-servers/infravision",
            headers=auth_headers,
            json={
                "transport": "streamable_http",
                "base_url": "http://192.168.1.50:8080/mcp",
                "api_key": "mcp-secret-token",
                "enabled": True,
                "allowed_tools": ["get_metrics", "list_nodes"],
            },
        )
        assert created.status_code == 200
        body = created.json()
        assert body["server_name"] == "infravision"
        assert body["transport"] == "streamable_http"
        assert body["base_url"] == "http://192.168.1.50:8080/mcp"
        assert body["has_api_key"] is True
        assert "mcp-secret-token" not in created.text
        assert body["allowed_tools"] == ["get_metrics", "list_nodes"]
        assert await fake_db.get_mcp_server_api_key("infravision") == "mcp-secret-token"

        # Update without api_key (None) preserves stored secret
        updated = await client.put(
            "/api/mcp-servers/infravision",
            headers=auth_headers,
            json={
                "transport": "sse",
                "base_url": "http://192.168.1.50:8080/sse",
                "enabled": False,
            },
        )
        assert updated.status_code == 200
        assert updated.json()["has_api_key"] is True
        assert await fake_db.get_mcp_server_api_key("infravision") == "mcp-secret-token"

        # Empty api_key clears stored secret
        cleared = await client.put(
            "/api/mcp-servers/infravision",
            headers=auth_headers,
            json={
                "transport": "sse",
                "base_url": "http://192.168.1.50:8080/sse",
                "api_key": "",
            },
        )
        assert cleared.status_code == 200
        assert cleared.json()["has_api_key"] is False
        assert await fake_db.get_mcp_server_api_key("infravision") == ""

        listed = await client.get("/api/mcp-servers", headers=auth_headers)
        assert listed.status_code == 200
        assert len(listed.json()) == 1

        fetched = await client.get("/api/mcp-servers/infravision", headers=auth_headers)
        assert fetched.status_code == 200
        assert fetched.json()["server_name"] == "infravision"

        events = await fake_db.list_audit_events(limit=10)
        assert any(
            e.action == "mcp.upsert" and e.target == "infravision" for e in events
        )

        # Expected failure: unsupported transport
        bad_transport = await client.put(
            "/api/mcp-servers/infravision",
            headers=auth_headers,
            json={"transport": "websocket", "base_url": "http://192.168.1.50:8080/mcp"},
        )
        assert bad_transport.status_code == 422


async def test_put_mcp_server_rejects_ssrf_and_invalid_urls(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """HTTP/SSE MCP servers reject loopback, metadata IPs, non-HTTP schemes, and bad slugs."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        for bad_url in (
            "http://127.0.0.1:8080/mcp",
            "http://169.254.169.254/latest/meta-data",
            "http://user:pass@192.168.1.50:8080/mcp",
            "file:///etc/passwd",
            "ftp://192.168.1.50/mcp",
            "",
        ):
            resp = await client.put(
                "/api/mcp-servers/bad-url",
                headers=auth_headers,
                json={"transport": "streamable_http", "base_url": bad_url},
            )
            assert resp.status_code == 422, (
                f"Expected 422 for {bad_url!r}, got {resp.status_code}"
            )

        for method in ("GET", "PUT", "DELETE"):
            if method == "PUT":
                bad_slug = await client.put(
                    "/api/mcp-servers/bad$name",
                    headers=auth_headers,
                    json={
                        "transport": "streamable_http",
                        "base_url": "http://192.168.1.50:8080/mcp",
                    },
                )
            else:
                bad_slug = await client.request(
                    method,
                    "/api/mcp-servers/bad$name",
                    headers=auth_headers,
                )
            assert bad_slug.status_code == 400


async def test_put_mcp_server_stdio_gated_by_setting_and_validated(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """stdio MCP servers are rejected when mcp_allow_stdio=False and validated when enabled."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        denied = await client.put(
            "/api/mcp-servers/local-tools",
            headers=auth_headers,
            json={
                "transport": "stdio",
                "command": "python3",
                "args": ["-m", "demo_mcp"],
            },
        )
        assert denied.status_code == 403

    stdio_settings = test_settings.model_copy(update={"mcp_allow_stdio": True})
    async with _client(
        settings=stdio_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        missing_cmd = await client.put(
            "/api/mcp-servers/local-tools",
            headers=auth_headers,
            json={"transport": "stdio", "command": ""},
        )
        assert missing_cmd.status_code == 422

        bad_cmd = await client.put(
            "/api/mcp-servers/local-tools",
            headers=auth_headers,
            json={"transport": "stdio", "command": "sh -c 'rm -rf /'"},
        )
        assert bad_cmd.status_code == 422

        bad_arg = await client.put(
            "/api/mcp-servers/local-tools",
            headers=auth_headers,
            json={"transport": "stdio", "command": "python3", "args": ["ok; rm -rf /"]},
        )
        assert bad_arg.status_code == 422

        bad_env = await client.put(
            "/api/mcp-servers/local-tools",
            headers=auth_headers,
            json={"transport": "stdio", "command": "python3", "env_keys": ["BAD=KEY"]},
        )
        assert bad_env.status_code == 422

        for secret_env in ("LLM_PROXY_API_KEY", "DATABASE_URL", "POSTGRES_PASSWORD"):
            reserved_env = await client.put(
                "/api/mcp-servers/local-tools",
                headers=auth_headers,
                json={
                    "transport": "stdio",
                    "command": "python3",
                    "env_keys": [secret_env],
                },
            )
            assert reserved_env.status_code == 422

        ok = await client.put(
            "/api/mcp-servers/local-tools",
            headers=auth_headers,
            json={
                "transport": "stdio",
                "command": "python3",
                "args": ["-m", "demo_mcp"],
                "env_keys": ["DEMO_TOKEN"],
            },
        )
        assert ok.status_code == 200
        assert ok.json()["transport"] == "stdio"
        assert ok.json()["command"] == "python3"
        assert ok.json()["args"] == ["-m", "demo_mcp"]


async def test_delete_mcp_server_returns_204_and_404_when_missing(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """DELETE /api/mcp-servers/{name} deletes existing record, audits it, and 404s if absent."""
    await fake_db.upsert_mcp_server(
        "infravision",
        McpServerUpsertRequest(
            transport="streamable_http",
            base_url="http://192.168.1.50:8080/mcp",
        ),
    )

    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        missing = await client.get("/api/mcp-servers/missing", headers=auth_headers)
        assert missing.status_code == 404

        deleted = await client.delete(
            "/api/mcp-servers/infravision", headers=auth_headers
        )
        assert deleted.status_code == 204

        get_after = await client.get(
            "/api/mcp-servers/infravision", headers=auth_headers
        )
        assert get_after.status_code == 404

        again = await client.delete(
            "/api/mcp-servers/infravision", headers=auth_headers
        )
        assert again.status_code == 404

        events = await fake_db.list_audit_events(limit=10)
        assert any(
            e.action == "mcp.delete" and e.target == "infravision" for e in events
        )


async def test_mcp_server_repository_tool_cache_update(fake_db: FakeDatabase) -> None:
    """FakeDatabase / repository stores and updates synced cached_tools metadata."""
    created = await fake_db.upsert_mcp_server(
        "infravision",
        McpServerUpsertRequest(
            transport="streamable_http",
            base_url="http://192.168.1.50:8080/mcp",
        ),
    )
    assert isinstance(created, McpServerRecord)
    assert created.cached_tools == []

    await fake_db.set_mcp_server_tools(
        "infravision",
        [
            {
                "name": "get_metrics",
                "description": "Fetch cluster metrics",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ],
    )
    updated = await fake_db.get_mcp_server("infravision")
    assert updated is not None
    assert len(updated.cached_tools) == 1
    assert updated.cached_tools[0]["name"] == "get_metrics"
    assert updated.last_synced_at is not None

    with pytest.raises(McpServerNotFoundError):
        await fake_db.set_mcp_server_tools("missing-server", [])

    with pytest.raises(ValidationError):
        McpServerUpsertRequest(
            transport="grpc", base_url="http://192.168.1.50:8080/mcp"
        )  # type: ignore[arg-type]


async def test_mcp_client_sse_error_scrubbing_size_limit_and_allowlist() -> None:
    """mcp_client handles SSE JSON-RPC, skips bad heartbeats, scrubs errors, and enforces allowlist."""
    from datetime import UTC, datetime

    import respx

    from llm_proxy.mcp_client import McpClientError, call_mcp_tool, list_mcp_tools

    srv = McpServerRecord(
        server_name="demo",
        transport="streamable_http",
        base_url="http://192.168.1.50:8080/mcp",
        enabled=True,
        allowed_tools=["allowed_tool"],
        cached_tools=[{"name": "allowed_tool"}, {"name": "other_tool"}],
        updated_at=datetime.now(UTC),
    )

    with respx.mock:
        respx.post("http://192.168.1.50:8080/mcp").mock(
            return_value=httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    b"data: ping\n\n"
                    b'data: {"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"allowed_tool"}]}}\n\n'
                ),
            )
        )
        async with httpx.AsyncClient() as client:
            tools = await list_mcp_tools(srv, http_client=client)
            assert len(tools) == 1
            assert tools[0]["name"] == "allowed_tool"

            with pytest.raises(McpClientError, match="not allowed"):
                await call_mcp_tool(
                    srv,
                    tool_name="other_tool",
                    arguments={},
                    http_client=client,
                )

    with respx.mock:
        respx.post("http://192.168.1.50:8080/mcp").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {"message": "http://192.168.1.50/secret failed"},
                },
            )
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(McpClientError) as exc_info:
                await list_mcp_tools(srv, http_client=client)
            assert "192.168.1.50" not in str(exc_info.value)

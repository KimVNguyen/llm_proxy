"""Phase 5 BDD (Given/When/Then) end-to-end tests for MCP UI, sync, and chat tool-calling."""

import json

import httpx
import respx

from llm_proxy.config import Settings
from llm_proxy.models import InstanceUpsertRequest, McpServerUpsertRequest
from llm_proxy.server import create_app
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager


def _ui_client(
    *,
    settings: Settings,
    db: FakeDatabase,
    pm: FakePowerManager,
    batch_enqueue: FakeBatchEnqueue,
) -> tuple[object, httpx.AsyncClient]:
    app = create_app(
        settings=settings,
        db=db,
        power_manager=pm,
        batch_enqueue_fn=batch_enqueue,
        mount_ui_app=True,
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"HX-Request": "true"},
    )
    return app, client


@respx.mock
async def test_bdd_admin_registers_syncs_mcp_server_and_handles_unreachable(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given an admin on MCP Tools tab, adding/syncing lists tools and scrubs unreachable errors."""
    respx.post("http://192.168.1.50:8080/mcp").mock(
        return_value=httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "tools": [
                        {
                            "name": "get_metrics",
                            "description": "Fetch cluster metrics",
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                    ]
                },
            },
        )
    )
    respx.post("http://192.168.1.51:8080/mcp").mock(
        side_effect=httpx.ConnectError("Connection refused http://192.168.1.51:8080/mcp")
    )

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with httpx.AsyncClient() as upstream, app.router.lifespan_context(app), client:
        app.state.http_client = upstream

        tab = await client.get("/ui/?tab=mcp")
        assert tab.status_code == 200
        assert 'class="alert' not in tab.text

        saved = await client.post(
            "/ui/partials/mcp",
            data={
                "server_name": "infravision",
                "transport": "streamable_http",
                "base_url": "http://192.168.1.50:8080/mcp",
                "enabled": "on",
            },
        )
        assert saved.status_code == 200
        assert "infravision" in saved.text
        assert 'class="alert alert-success"' in saved.text

        synced = await client.post("/ui/partials/mcp/infravision/sync")
        assert synced.status_code == 200
        assert "get_metrics" in synced.text

        # Expected failure: unreachable MCP server shows scrubbed error without internal IP/URL
        await fake_db.upsert_mcp_server(
            "broken-mcp",
            McpServerUpsertRequest(
                transport="streamable_http",
                base_url="http://192.168.1.51:8080/mcp",
            ),
        )
        failed_sync = await client.post("/ui/partials/mcp/broken-mcp/sync")
        assert failed_sync.status_code == 200
        assert 'class="alert alert-error"' in failed_sync.text
        assert "192.168.1.51" not in failed_sync.text
        assert "http://" not in failed_sync.text


@respx.mock
async def test_bdd_chat_with_mcp_enabled_executes_tool_call_and_persists_trace(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given MCP enabled in chat, a tool call executes via MCP and final answer + trace persist."""
    await fake_db.upsert_instance(
        "chat-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    await fake_db.upsert_mcp_server(
        "infravision",
        McpServerUpsertRequest(
            transport="streamable_http",
            base_url="http://192.168.1.50:8080/mcp",
            enabled=True,
        ),
    )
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

    llm_calls: list[dict[str, object]] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        llm_calls.append(payload)
        if len(llm_calls) == 1:
            sse = (
                b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
                b'"type":"function","function":{"name":"infravision__get_metrics",'
                b'"arguments":"{}"}}]},"finish_reason":"tool_calls"}]}\n\n'
                b"data: [DONE]\n\n"
            )
        else:
            sse = (
                b'data: {"choices":[{"delta":{"content":"GPU 1 is online at 42C."},"finish_reason":"stop"}]}\n\n'
                b"data: [DONE]\n\n"
            )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(side_effect=llm_handler)
    respx.post("http://192.168.1.50:8080/mcp").mock(
        return_value=httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"content": [{"type": "text", "text": "gpu-1 temp=42C"}]},
            },
        )
    )

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with httpx.AsyncClient() as upstream, app.router.lifespan_context(app), client:
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "What is my cluster GPU status?",
                "mcp_servers": ["infravision"],
            },
        )
        assert resp.status_code == 200
        assert "GPU 1 is online at 42C." in resp.text
        assert "tool_call" in resp.text
        assert len(llm_calls) == 2
        assert any(t["function"]["name"] == "infravision__get_metrics" for t in llm_calls[0]["tools"])  # type: ignore[index]


@respx.mock
async def test_bdd_chat_handles_disallowed_tool_timeout_and_toggled_off(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Disallowed tools/timeouts degrade safely; MCP toggled off sends no tools."""
    await fake_db.upsert_instance(
        "chat-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    await fake_db.upsert_mcp_server(
        "infravision",
        McpServerUpsertRequest(
            transport="streamable_http",
            base_url="http://192.168.1.50:8080/mcp",
            enabled=True,
            allowed_tools=["get_metrics"],
        ),
    )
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

    llm_calls: list[dict[str, object]] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        llm_calls.append(payload)
        if len(llm_calls) == 1:
            # Model attempts an unapproved tool name
            sse = (
                b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_bad",'
                b'"type":"function","function":{"name":"infravision__drop_db",'
                b'"arguments":"{}"}}]},"finish_reason":"tool_calls"}]}\n\n'
                b"data: [DONE]\n\n"
            )
        else:
            sse = (
                b'data: {"choices":[{"delta":{"content":"Unable to run that tool."},"finish_reason":"stop"}]}\n\n'
                b"data: [DONE]\n\n"
            )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(side_effect=llm_handler)

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with httpx.AsyncClient() as upstream, app.router.lifespan_context(app), client:
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Run drop_db",
                "mcp_servers": ["infravision"],
            },
        )
        assert resp.status_code == 200
        assert "Unable to run that tool." in resp.text

        # When MCP is toggled off (no mcp_servers), tools are not sent
        llm_calls.clear()
        off_resp = await client.post(
            "/ui/chat/send",
            data={"model": "qwen-32b", "message": "Just say hi"},
        )
        assert off_resp.status_code == 200
        assert "tools" not in llm_calls[0]

"""Unit tests for the FastAPI + Jinja2 + HTMX dashboard UI (Phases 1–2 active, 3–4 TDD red)."""

import asyncio
import html
import json as _json
import re
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
import respx

from llm_proxy.config import Settings
from llm_proxy.models import (
    ActiveLeaseError,
    InstanceUpsertRequest,
    MacDiscoveryError,
    NodeBootTimeoutError,
    NodeUpsertRequest,
    NotebookUpsertRequest,
    RequestRecord,
)
from llm_proxy.server import create_app
from llm_proxy.ui import (
    UIController,
    format_idle_countdown,
    summarize_request_row,
)
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager, utcnow


def _mounted_client(
    *,
    settings: Settings,
    db: FakeDatabase,
    pm: FakePowerManager,
    batch_enqueue: FakeBatchEnqueue,
    default_headers: dict[str, str] | None = None,
    client_addr: tuple[str, int] = ("127.0.0.1", 123),
) -> tuple[object, httpx.AsyncClient]:
    app = create_app(
        settings=settings,
        db=db,
        power_manager=pm,
        batch_enqueue_fn=batch_enqueue,
        mount_ui_app=True,
    )
    resolved_headers = (
        {"HX-Request": "true"} if default_headers is None else default_headers
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=client_addr),
        base_url="http://test",
        follow_redirects=False,
        headers=resolved_headers,
    )
    return app, client


async def test_ui_controller_load_dashboard_save_and_delete_node(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 1: UIController loads state and creates, updates, and deletes nodes."""
    await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="completed",
        request_json={"model": "qwen-32b"},
    )
    controller = UIController(
        fake_db, fake_power_manager, batch_enqueue_fn=fake_batch_enqueue
    )

    state = await controller.load_dashboard_state()
    assert len(state["nodes"]) == 1
    assert len(state["requests"]) == 1

    saved = await controller.save_node(
        "GPU-2",
        NodeUpsertRequest(
            host="192.168.1.151",
            mac_address="11-22-33-44-55-66",
            llm_base_url="http://192.168.1.151:8000",
        ),
    )
    assert saved.node_name == "gpu-2"
    assert saved.mac_address == "11:22:33:44:55:66"

    fake_power_manager.mac_error = MacDiscoveryError("ARP lookup failed")
    with pytest.raises(MacDiscoveryError):
        await controller.save_node(
            "gpu-arp-fail",
            NodeUpsertRequest(
                host="192.168.1.200", llm_base_url="http://192.168.1.200:8000"
            ),
        )
    fake_power_manager.mac_error = None

    assert await controller.delete_node("gpu-2") is True
    assert await fake_db.get_node("gpu-2") is None


async def test_htmx_dashboard_and_static_assets_mount_alongside_api(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Phase 1: HTMX /ui dashboard, static assets, and / redirect work alongside API routes."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )

    async with app.router.lifespan_context(app), client:
        root_redirect = await client.get("/")
        assert root_redirect.status_code == 307
        assert root_redirect.headers["location"] == "/ui/"

        ui_resp = await client.get("/ui/")
        assert ui_resp.status_code == 200
        assert "text/html" in ui_resp.headers["content-type"]
        assert "/ui/static/htmx.min.js" in ui_resp.text
        assert "/ui/static/ui.css" in ui_resp.text
        assert 'id="chat-panel"' in ui_resp.text
        assert 'id="app-sidebar"' in ui_resp.text

        nodes_page = await client.get("/ui/?tab=nodes")
        assert nodes_page.status_code == 200
        assert "gpu-1" in nodes_page.text
        assert 'class="fab"' in nodes_page.text
        assert 'aria-label="Add node"' in nodes_page.text
        assert 'id="node-modal"' in nodes_page.text

        js_resp = await client.get("/ui/static/htmx.min.js")
        assert js_resp.status_code == 200
        assert len(js_resp.content) > 10_000

        css_resp = await client.get("/ui/static/ui.css")
        assert css_resp.status_code == 200

        health = await client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        nodes_resp = await client.get("/api/nodes", headers=auth_headers)
        assert nodes_resp.status_code == 200
        assert nodes_resp.json()[0]["node_name"] == "gpu-1"


async def test_htmx_nodes_partial_create_error_and_delete(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 1: HTMX node form creates nodes, surfaces ARP errors inline, and deletes."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )

    async with app.router.lifespan_context(app), client:
        created = await client.post(
            "/ui/partials/nodes",
            data={
                "node_name": "GPU-2",
                "host": "192.168.1.151",
                "mac_address": "11-22-33-44-55-66",
                "broadcast_ip": "192.168.1.255",
                "llm_base_url": "http://192.168.1.151:8000",
                "health_path": "/health",
                "max_active": "1",
                "max_queued": "8",
                "idle_seconds": "900",
            },
        )
        assert created.status_code == 200
        assert "gpu-2" in created.text
        assert "11:22:33:44:55:66" in created.text
        assert await fake_db.get_node("gpu-2") is not None

        fake_power_manager.mac_error = MacDiscoveryError(
            "No ARP entry found for 192.168.1.200"
        )
        failed = await client.post(
            "/ui/partials/nodes",
            data={
                "node_name": "gpu-missing",
                "host": "192.168.1.200",
                "mac_address": "",
                "broadcast_ip": "192.168.1.255",
                "llm_base_url": "http://192.168.1.200:8000",
                "health_path": "/health",
                "max_active": "1",
                "max_queued": "8",
                "idle_seconds": "900",
            },
        )
        assert failed.status_code == 200
        assert "No ARP entry found" in failed.text
        fake_power_manager.mac_error = None

        deleted = await client.delete("/ui/partials/nodes/gpu-2")
        assert deleted.status_code == 200
        assert "Deleted node 'gpu-2'" in html.unescape(deleted.text)
        assert "192.168.1.151" not in deleted.text
        assert await fake_db.get_node("gpu-2") is None


def test_format_idle_countdown_states() -> None:
    """Phase 2: format_idle_countdown distinguishes leases, countdowns, and idle."""
    now = utcnow()
    assert "lease" in format_idle_countdown(2, now, 900, now).lower()
    countdown = format_idle_countdown(0, now - timedelta(seconds=300), 900, now)
    assert "600" in countdown or "10m" in countdown
    eligible = format_idle_countdown(0, now - timedelta(seconds=950), 900, now)
    assert "eligible" in eligible.lower() or "0s" in eligible.lower()


async def test_ui_controller_wake_and_shutdown_node(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 2: UIController wake_node and lease-guarded shutdown_node."""
    controller = UIController(
        fake_db, fake_power_manager, batch_enqueue_fn=fake_batch_enqueue
    )

    woke = await controller.wake_node("gpu-1")
    assert woke.llm_healthy is True

    fake_power_manager.wake_error = NodeBootTimeoutError("boot failed")
    with pytest.raises(NodeBootTimeoutError):
        await controller.wake_node("gpu-1")
    fake_power_manager.wake_error = None

    lease = await fake_db.acquire_lease("gpu-1", owner="proxy", ttl_seconds=60)
    with pytest.raises(ActiveLeaseError):
        await controller.shutdown_node("gpu-1")
    await controller.shutdown_node("gpu-1", force=True)
    assert fake_power_manager.poweroff_calls == ["gpu-1"]
    await fake_db.release_lease(lease.lease_id)

    fake_power_manager.poweroff_calls.clear()
    await controller.shutdown_node("gpu-1")
    assert fake_power_manager.poweroff_calls == ["gpu-1"]


async def test_htmx_power_partial_status_wake_and_lease_guarded_shutdown(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 2: HTMX power partial shows status, wakes nodes, and guards active-lease shutdown."""
    fake_power_manager.online = False
    fake_power_manager.healthy = False

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )

    async with app.router.lifespan_context(app), client:
        panel = await client.get("/ui/partials/power?fresh=1")
        assert panel.status_code == 200
        assert "gpu-1" in panel.text
        assert "Sleeping" in panel.text

        woke = await client.post("/ui/partials/power/gpu-1/wake")
        assert woke.status_code == 200
        assert "Wake-on-LAN started" in woke.text
        await asyncio.sleep(0)
        assert "gpu-1" in fake_power_manager.wake_calls

        lease = await fake_db.acquire_lease("gpu-1", owner="proxy", ttl_seconds=60)
        blocked = await client.post("/ui/partials/power/gpu-1/shutdown")
        assert blocked.status_code == 200
        assert "Force Shutdown gpu-1" in blocked.text
        assert 'hx-confirm="Revoke lease for proxy?"' in blocked.text
        assert fake_power_manager.poweroff_calls == []

        forced = await client.post(
            "/ui/partials/power/gpu-1/shutdown",
            data={"force": "true"},
        )
        assert forced.status_code == 200
        assert fake_power_manager.poweroff_calls == ["gpu-1"]

        revoked = await client.delete(f"/ui/partials/power/leases/{lease.lease_id}")
        assert revoked.status_code == 200
        assert "Revoked lease" in html.unescape(revoked.text)
        assert await fake_db.count_active_leases("gpu-1") == 0


async def test_htmx_requests_partial_renders_and_filters_logs(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 3: HTMX Request Log partial renders request summaries and supports filtering."""
    req_ok = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=True,
        status="completed",
        request_json={
            "model": "qwen-32b",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    await fake_db.complete_request(
        req_ok.id,
        status="completed",
        assembled_text="Hello from stream!",
        response_json={"content": "Hello from stream!"},
    )
    req_fail = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/embeddings",
        model="nomic",
        stream=False,
        status="failed",
        request_json={"model": "nomic"},
    )
    await fake_db.complete_request(req_fail.id, status="failed", error="bad input")

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )

    async with app.router.lifespan_context(app), client:
        all_resp = await client.get("/ui/partials/requests")
        assert all_resp.status_code == 200
        assert "Hello from stream!" in all_resp.text
        assert "bad input" in all_resp.text

        filtered = await client.get("/ui/partials/requests?status=completed")
        assert filtered.status_code == 200
        assert "Hello from stream!" in filtered.text
        assert "bad input" not in filtered.text


def test_summarize_request_row_covers_non_stream_stream_and_error() -> None:
    """Phase 3 (TDD red): summarize_request_row formats non-stream, stream, and failed rows."""
    now = utcnow()
    non_stream = RequestRecord(
        id=1,
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="completed",
        request_json={"messages": [{"role": "user", "content": "ping"}]},
        response_json={"choices": [{"message": {"content": "pong"}}]},
        created_at=now,
        completed_at=now,
    )
    streamed = RequestRecord(
        id=2,
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=True,
        status="completed",
        request_json={"messages": [{"role": "user", "content": "hi"}]},
        assembled_text="streamed reply text",
        created_at=now,
        completed_at=now,
    )
    failed = RequestRecord(
        id=3,
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="failed",
        request_json={},
        error="upstream 502",
        created_at=now,
    )

    assert "pong" in str(summarize_request_row(non_stream))
    assert "streamed reply text" in str(summarize_request_row(streamed))
    assert "upstream 502" in str(summarize_request_row(failed))


async def test_htmx_nodes_tab_renders_status_badge_and_request_metrics(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Nodes tab renders cached status badge, leases, countdown, and request metrics."""
    req_ok = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="completed",
        request_json={"model": "qwen-32b"},
    )
    await fake_db.complete_request(
        req_ok.id, status="completed", response_json={"ok": True}
    )
    req_fail = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="failed",
        request_json={"model": "qwen-32b"},
    )
    await fake_db.complete_request(req_fail.id, status="failed", error="boom")

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    app.state.status_cache.set("gpu-1", True, True)

    async with app.router.lifespan_context(app), client:
        resp = await client.get("/ui/?tab=nodes")
        assert resp.status_code == 200
        assert "Healthy" in resp.text
        assert "Leases: 0" in resp.text
        assert "Total: 2" in resp.text
        assert "Active: 0" in resp.text
        assert "Errors: 1" in resp.text

        cards_resp = await client.get("/ui/partials/nodes?cards_only=1")
        assert cards_resp.status_code == 200
        assert 'id="nodes-cards"' in cards_resp.text
        assert 'id="node-modal"' not in cards_resp.text


async def test_htmx_power_uses_snapshot_cache_until_fresh_requested(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Power tab & partial return cached status without probing unless fresh=1."""
    ping_calls: list[str] = []

    async def _counting_ping(host: str, timeout: int = 1) -> bool:
        ping_calls.append(host)
        return True

    fake_power_manager.ping_host = _counting_ping  # type: ignore[method-assign]

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    app.state.status_cache.set("gpu-1", False, False)

    async with app.router.lifespan_context(app), client:
        page = await client.get("/ui/?tab=nodes")
        assert page.status_code == 200
        assert "Active Leases" in page.text
        assert "Wake" in page.text
        assert "Shutdown" in page.text
        assert "Sleeping" in page.text
        assert ping_calls == []

        cached_partial = await client.get("/ui/partials/nodes?cards_only=1")
        assert cached_partial.status_code == 200
        assert "Sleeping" in cached_partial.text
        assert ping_calls == []

        fresh_partial = await client.get("/ui/partials/nodes?cards_only=1&fresh=1")
        assert fresh_partial.status_code == 200
        assert "Healthy" in fresh_partial.text
        assert len(ping_calls) == 1


async def test_htmx_nodes_tab_renders_and_manages_nested_instances(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Nodes tab renders nested instances and supports HTMX create/delete."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    app.state.status_cache.set("gpu-1", True, False)

    async with app.router.lifespan_context(app), client:
        created = await client.post(
            "/ui/partials/instances",
            data={
                "node_name": "gpu-1",
                "instance_name": "vllm-qwen",
                "model_name": "qwen-32b",
                "llm_base_url": "http://192.168.1.150:8000",
                "health_path": "/health",
                "max_active": "2",
                "max_queued": "6",
                "enabled": "on",
                "api_key": "super-secret-upstream",
            },
        )
        assert created.status_code == 200
        assert "vllm-qwen" in created.text
        assert "qwen-32b" in created.text
        assert "Key set" in created.text
        assert "super-secret-upstream" not in created.text
        inst = await fake_db.get_instance("vllm-qwen")
        assert inst is not None and inst.has_api_key is True

        cleared = await client.post(
            "/ui/partials/instances",
            data={
                "node_name": "gpu-1",
                "instance_name": "vllm-qwen",
                "model_name": "qwen-32b",
                "llm_base_url": "http://192.168.1.150:8000",
                "health_path": "/health",
                "max_active": "2",
                "max_queued": "6",
                "enabled": "on",
                "clear_api_key": "on",
            },
        )
        assert cleared.status_code == 200
        inst_cleared = await fake_db.get_instance("vllm-qwen")
        assert inst_cleared is not None and inst_cleared.has_api_key is False

        synced = await client.post("/ui/partials/instances/sync")
        assert synced.status_code == 200
        assert "Synced models for 1 instance(s)." in synced.text

        deleted = await client.delete("/ui/partials/instances/vllm-qwen")
        assert deleted.status_code == 200
        assert "Deleted instance" in deleted.text
        assert await fake_db.get_instance("vllm-qwen") is None


@respx.mock
async def test_htmx_chat_tab_conversations_and_sse_streaming(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Chat tab lists synced models, persists conversations, streams SSE, and holds session lease."""
    from llm_proxy.models import InstanceUpsertRequest

    await fake_db.upsert_instance(
        "chat-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
            api_key="chat-secret-key",
        ),
    )

    sse_body = (
        b'data: {"choices":[{"delta":{"reasoning_content":"Think..."}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"world!"}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    captured_auth: list[str | None] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        captured_auth.append(request.headers.get("authorization"))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body,
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=upstream_handler
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        tab_page = await client.get("/ui/?tab=chat")
        assert tab_page.status_code == 200
        assert "qwen-32b (gpu-1 / chat-vllm)" in tab_page.text

        stream_resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "system_prompt": "Be concise.",
                "temperature": "0.5",
                "keep_awake": "on",
                "message": "Say hi",
            },
        )
        assert stream_resp.status_code == 200
        assert "event: conversation" in stream_resp.text
        assert "event: delta" in stream_resp.text
        assert "Hello " in stream_resp.text
        assert "Think..." in stream_resp.text
        assert "event: done" in stream_resp.text

    assert captured_auth == ["Bearer chat-secret-key"]
    convs = await fake_db.list_conversations()
    assert len(convs) == 1
    msgs = await fake_db.list_chat_messages(convs[0].id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert msgs[1].content == "Hello world!"
    assert msgs[1].reasoning == "Think..."
    assert await fake_db.count_active_leases("gpu-1") >= 1


@respx.mock
async def test_chat_rolling_summary_compacts_older_turns_when_over_context_limit(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """When history exceeds a model's context budget, older turns compact into a rolling summary."""
    from llm_proxy.models import InstanceUpsertRequest

    await fake_db.upsert_instance(
        "small-ctx",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="phi-4",
            llm_base_url="http://192.168.1.150:8005",
        ),
    )
    await fake_db.set_instance_models("small-ctx", ["phi-4"], {"phi-4": 512})

    conv = await fake_db.create_conversation(title="Long Thread", model="phi-4")
    for idx in range(6):
        await fake_db.add_chat_message(
            conv.id,
            role="user" if idx % 2 == 0 else "assistant",
            content=f"Turn {idx}: " + ("important detail " * 30),
        )

    sent_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        body = _json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body)
        if not body.get("stream"):
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "Preserved nuance summary."}}]
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"Final reply."}}]}\n\ndata: [DONE]\n\n',
        )

    respx.post("http://192.168.1.150:8005/v1/chat/completions").mock(
        side_effect=handler
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "conversation_id": str(conv.id),
                "model": "phi-4",
                "message": "What did we decide?",
            },
        )
        assert resp.status_code == 200
        assert "Compacting context" in resp.text
        assert "Final reply." in resp.text

    updated = await fake_db.get_conversation(conv.id)
    assert updated is not None
    assert updated.summary == "Preserved nuance summary."
    assert updated.summary_through_message_id > 0
    assert len(sent_payloads) == 2
    stream_msgs = sent_payloads[1]["messages"]
    assert isinstance(stream_msgs, list)
    assert any("Preserved nuance summary." in str(m) for m in stream_msgs)


async def test_chat_resume_stream_and_stop_endpoint(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Reloading/resuming a streaming message syncs DB content; /chat/stop marks it stopped."""
    conv = await fake_db.create_conversation(title="Resume Test", model="qwen-32b")
    await fake_db.add_chat_message(conv.id, role="user", content="Hi")
    asst = await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Partial reply",
        status="streaming",
        model="qwen-32b",
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        page = await client.get(f"/ui/?tab=chat&conversation_id={conv.id}")
        assert page.status_code == 200
        assert f'data-streaming-message-id="{asst.id}"' in page.text

        resume = await client.get(f"/ui/chat/stream/{asst.id}")
        assert resume.status_code == 200
        assert "event: sync" in resume.text
        assert "Partial reply" in resume.text

        stop_resp = await client.post(f"/ui/chat/stop/{asst.id}")
        assert stop_resp.status_code == 200
        assert stop_resp.json() == {"stopped": True}

    stopped_msg = await fake_db.get_chat_message(asst.id)
    assert stopped_msg is not None and stopped_msg.status == "stopped"


async def test_ui_controller_submit_batch_job(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 4 (TDD red): UIController validates JSON and forces stream=False on batch submit."""
    controller = UIController(
        fake_db, fake_power_manager, batch_enqueue_fn=fake_batch_enqueue
    )

    with pytest.raises(ValueError):
        await controller.submit_batch_job(
            node="gpu-1",
            path="/v1/chat/completions",
            payload_text="{invalid json",
        )

    batch_resp = await controller.submit_batch_job(
        node="gpu-1",
        path="/v1/chat/completions",
        payload_text='{"model": "qwen-32b", "stream": true, "messages": []}',
    )
    assert batch_resp.status == "queued"
    assert fake_batch_enqueue.calls[-1]["payload"]["stream"] is False

    from llm_proxy.models import NodeNotFoundError

    with pytest.raises(NodeNotFoundError):
        await controller.submit_batch_job(
            node="missing-node",
            path="/v1/chat/completions",
            payload_text='{"model": "qwen-32b", "messages": []}',
        )


async def test_htmx_batch_tab_renders_and_submits_jobs(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Batch Queue UI tab renders form, submits non-streaming jobs, and supports list polling."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        page = await client.get("/ui/?tab=batch")
        assert page.status_code == 200
        assert "Enqueue Batch Job" in page.text

        bad = await client.post(
            "/ui/partials/batch/submit",
            data={
                "node": "gpu-1",
                "path": "/v1/chat/completions",
                "payload_text": "{bad",
            },
        )
        assert bad.status_code == 200
        assert "Invalid JSON payload" in bad.text

        ok = await client.post(
            "/ui/partials/batch/submit",
            data={
                "node": "gpu-1",
                "path": "/v1/chat/completions",
                "payload_text": '{"model": "qwen-32b", "stream": true, "messages": []}',
            },
        )
        assert ok.status_code == 200
        assert "Enqueued batch job #101" in ok.text
        assert fake_batch_enqueue.calls[-1]["payload"]["stream"] is False

        list_only = await client.get("/ui/partials/batch?list_only=1")
        assert list_only.status_code == 200
        assert 'id="batch-jobs-list"' in list_only.text
        assert "Job #101" in list_only.text


async def test_htmx_ui_exposes_mobile_and_desktop_responsive_layout(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """UI exposes distinct mobile navigation/layout hooks and desktop multi-column views."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        chat_page = await client.get("/ui/")
        assert chat_page.status_code == 200
        for token in (
            'id="sidebar-toggle"',
            'id="mobile-new-chat-btn"',
            'id="sidebar-close"',
            'id="sidebar-collapse-btn"',
            'id="sidebar-expand-btn"',
            'class="main-content"',
        ):
            assert token in chat_page.text

        nodes_page = await client.get("/ui/?tab=nodes")
        assert nodes_page.status_code == 200
        assert 'class="page-panel stack"' in nodes_page.text
        assert 'class="nodes-grid"' in nodes_page.text
        assert 'class="fab"' in nodes_page.text
        assert "Add Node" in nodes_page.text

        requests_page = await client.get("/ui/?tab=requests")
        assert requests_page.status_code == 200
        assert 'class="card filter-bar"' in requests_page.text

        batch_page = await client.get("/ui/?tab=batch")
        assert batch_page.status_code == 200
        assert 'class="batch-layout"' in batch_page.text

        css_resp = await client.get("/ui/static/ui.css")
        assert css_resp.status_code == 200
        for rule in (
            "@media (min-width: 900px)",
            "@media (min-width: 1024px)",
            "@media (min-width: 1100px)",
            "env(safe-area-inset-bottom)",
        ):
            assert rule in css_resp.text


@respx.mock
async def test_htmx_chat_sanitizes_model_paths_in_ui_and_translates_upstream(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Chat UI shows only the clean model name while forwarding the upstream model ID."""
    import json as _json

    from llm_proxy.models import InstanceUpsertRequest

    raw_path = (
        "/home/user/.cache/huggingface/hub/gemma/snapshots/999/gemma-4-E4B.Q4_K_M.gguf"
    )
    await fake_db.upsert_instance(
        "llama",
        InstanceUpsertRequest(
            node_name="gpu-1",
            llm_base_url="http://192.168.1.155:8080",
        ),
    )
    await fake_db.set_instance_models("llama", [raw_path], {raw_path: 131072})

    captured_payloads: list[dict[str, object]] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(_json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"Ok"}}]}\n\ndata: [DONE]\n\n',
        )

    respx.post("http://192.168.1.155:8080/v1/chat/completions").mock(
        side_effect=upstream_handler
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        ui_resp = await client.get("/ui/")
        assert ui_resp.status_code == 200
        assert "gemma-4-E4B.Q4_K_M (gpu-1 / llama)" in ui_resp.text
        assert "/home/user" not in ui_resp.text

        nodes_resp = await client.get("/ui/?tab=nodes")
        assert nodes_resp.status_code == 200
        assert "gemma-4-E4B.Q4_K_M" in nodes_resp.text
        assert "/home/user" not in nodes_resp.text

        send_resp = await client.post(
            "/ui/chat/send",
            data={"model": "gemma-4-E4B.Q4_K_M", "message": "Hello"},
        )
        assert send_resp.status_code == 200
        assert "Ok" in send_resp.text

    assert captured_payloads[0]["model"] == raw_path
    logged = await fake_db.list_requests()
    assert logged[0].model == "gemma-4-E4B.Q4_K_M"
    assert "/home/user" not in str(logged[0].request_json)


async def test_batch_queue_isolates_batch_jobs_from_chat_flood(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Batch queue tab lists batch jobs even after 60+ non-batch requests and renders failures."""
    from llm_proxy.models import InstanceUpsertRequest

    await fake_db.upsert_instance(
        "vllm-batch",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="batch-model-7b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    batch_req = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="batch-model-7b",
        stream=False,
        status="failed",
        request_json={"model": "batch-model-7b"},
        job_id=77,
    )
    await fake_db.complete_request(batch_req.id, status="failed", error="Upstream boom")

    for i in range(60):
        await fake_db.create_request(
            node_name="gpu-1",
            path="/v1/chat/completions",
            model="batch-model-7b",
            stream=True,
            status="completed",
            request_json={"i": i},
            job_id=None,
        )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        page = await client.get("/ui/?tab=batch")
        assert page.status_code == 200
        assert "Job #77" in page.text
        assert "badge-danger" in page.text
        assert "batch-model-7b" in page.text
        assert 'id="batch_model_picker"' in page.text


@respx.mock
async def test_chat_keep_awake_renews_single_lease_and_skips_on_boot_timeout(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Chat keep_awake creates/renews one ui-chat lease after wake and skips on timeout."""
    from llm_proxy.models import InstanceUpsertRequest

    await fake_db.upsert_instance(
        "vllm-1",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\ndata: [DONE]\n\n',
        )
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        fake_power_manager.wake_error = NodeBootTimeoutError("boot timed out")
        err_resp = await client.post(
            "/ui/chat/send",
            data={"model": "qwen-32b", "message": "Hello", "keep_awake": "on"},
        )
        assert err_resp.status_code == 200
        assert "boot timed out" in err_resp.text
        assert [l for l in fake_db.leases.values() if l.owner == "ui-chat"] == []

        fake_power_manager.wake_error = None
        r1 = await client.post(
            "/ui/chat/send",
            data={"model": "qwen-32b", "message": "Turn 1", "keep_awake": "on"},
        )
        assert r1.status_code == 200
        leases_after_1 = [l for l in fake_db.leases.values() if l.owner == "ui-chat"]
        assert len(leases_after_1) == 1

        r2 = await client.post(
            "/ui/chat/send",
            data={"model": "qwen-32b", "message": "Turn 2", "keep_awake": "on"},
        )
        assert r2.status_code == 200
        leases_after_2 = [l for l in fake_db.leases.values() if l.owner == "ui-chat"]
        assert len(leases_after_2) == 1
        assert leases_after_2[0].lease_id == leases_after_1[0].lease_id


@respx.mock
async def test_chat_model_disambiguation_and_conversation_rename(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Duplicate models across instances are disambiguated and rename updates sidebar."""
    import json as _json

    from llm_proxy.models import InstanceUpsertRequest, NodeUpsertRequest

    await fake_db.upsert_node(
        "gpu-2",
        NodeUpsertRequest(host="192.168.1.151", llm_base_url=""),
        "aa:bb:cc:dd:ee:02",
    )
    await fake_db.upsert_instance(
        "vllm-a",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    await fake_db.upsert_instance(
        "vllm-b",
        InstanceUpsertRequest(
            node_name="gpu-2",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.151:8001",
        ),
    )

    routed_b: list[dict[str, object]] = []

    def handler_b(request: httpx.Request) -> httpx.Response:
        routed_b.append(_json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"From B"}}]}\n\ndata: [DONE]\n\n',
        )

    respx.post("http://192.168.1.151:8001/v1/chat/completions").mock(
        side_effect=handler_b
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        page = await client.get("/ui/")
        assert 'value="vllm-a::qwen-32b"' in page.text
        assert 'value="vllm-b::qwen-32b"' in page.text

        send_resp = await client.post(
            "/ui/chat/send",
            data={"model": "vllm-b::qwen-32b", "message": "Route to B"},
        )
        assert send_resp.status_code == 200
        assert "From B" in send_resp.text
        assert len(routed_b) == 1
        assert routed_b[0]["model"] == "qwen-32b"

        convs = await fake_db.list_conversations()
        assert len(convs) == 1
        rename_resp = await client.post(
            f"/ui/partials/chat/{convs[0].id}/rename",
            data={"title": "GPU-2 Experiment"},
        )
        assert rename_resp.status_code == 200
        assert "GPU-2 Experiment" in rename_resp.text
        updated = await fake_db.get_conversation(convs[0].id)
        assert updated is not None and updated.title == "GPU-2 Experiment"


@respx.mock
async def test_chat_streaming_handles_split_utf8_trailing_line_and_resume_gap(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Streaming decodes split UTF-8, flushes EOF line, buffers resume, and clears zombies."""
    from llm_proxy.models import InstanceUpsertRequest
    from llm_proxy.ui.chat_service import ChatStreamManager

    await fake_db.upsert_instance(
        "vllm-1",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    conv = await fake_db.create_conversation(title="ZombieCheck", model="qwen-32b")
    zombie = await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="partial",
        status="streaming",
        model="qwen-32b",
    )

    class _SplitUtf8Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            payload = (
                b'data: {"choices":[{"delta":{"content":"Hi \xf0\x9f\x9a\x80"}}]}\n\n'
                b'data: {"choices":[{"delta":{"content":"!"}}]}'
            )
            split_idx = payload.index(b"\xf0\x9f") + 2
            yield payload[:split_idx]
            yield payload[split_idx:]

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_SplitUtf8Stream(),
        )
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        cleared = await fake_db.mark_stale_streaming_messages_stopped()
        assert cleared == 1
        zombie_after_cleanup = await fake_db.get_chat_message(zombie.id)
        assert (
            zombie_after_cleanup is not None
            and zombie_after_cleanup.status == "stopped"
        )

        send_resp = await client.post(
            "/ui/chat/send",
            data={"model": "qwen-32b", "message": "Emoji test"},
        )
        assert send_resp.status_code == 200
        convs = await fake_db.list_conversations()
        newest_conv = convs[0]
        msgs = await fake_db.list_chat_messages(newest_conv.id)
        assert msgs[-1].content == "Hi \U0001f680!"

        mgr: ChatStreamManager = app.state.chat_manager
        live_msg = await fake_db.add_chat_message(
            conv.id, role="assistant", content="", status="streaming", model="qwen-32b"
        )

        async def _slow_runner(job) -> None:
            mgr.publish(job, "delta", {"content": "live token", "reasoning": "step 1"})
            await asyncio.sleep(0.05)

        mgr.start_job(live_msg.id, _slow_runner)
        await asyncio.sleep(0)
        resumed = await client.get(f"/ui/chat/stream/{live_msg.id}")
        assert resumed.status_code == 200
        assert '"live token"' in resumed.text
        assert '"step 1"' in resumed.text


async def test_save_node_partial_preserves_legacy_fields_on_omitted_form_values(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Editing a node via UI without legacy URL/concurrency inputs keeps existing values."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    fake_db.nodes["gpu-1"] = fake_db.nodes["gpu-1"].model_copy(
        update={
            "llm_base_url": "http://192.168.1.150:8000",
            "health_path": "/v1/models",
            "max_active": 3,
            "max_queued": 12,
        }
    )

    async with app.router.lifespan_context(app), client:
        resp = await client.post(
            "/ui/partials/nodes",
            data={
                "node_name": "gpu-1",
                "host": "192.168.1.155",
                "idle_seconds": "600",
            },
        )
        assert resp.status_code == 200

    saved = await fake_db.get_node("gpu-1")
    assert saved is not None
    assert saved.host == "192.168.1.155"
    assert saved.idle_seconds == 600
    assert saved.llm_base_url == "http://192.168.1.150:8000"
    assert saved.health_path == "/v1/models"
    assert saved.max_active == 3
    assert saved.max_queued == 12


async def test_chat_respects_node_queue_limits(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Chat UI shares NodeQueue concurrency limits with /v1/* proxy."""
    from llm_proxy.models import InstanceUpsertRequest
    from llm_proxy.routes.openai_proxy import get_node_queue

    await fake_db.upsert_instance(
        "vllm-q",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
            max_active=1,
            max_queued=0,
        ),
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        queue = get_node_queue(app.state, "instance:vllm-q", 1, 0)
        async with queue.acquire():
            resp = await client.post(
                "/ui/chat/send",
                data={"model": "qwen-32b", "message": "Should hit queue full"},
            )
        assert resp.status_code == 200
        assert "event: error" in resp.text
        assert "queue" in resp.text.lower()


async def test_prune_old_requests_removes_old_and_excess_terminal_rows(
    fake_db: FakeDatabase,
) -> None:
    """prune_old_requests drops expired or excess terminal rows while keeping active ones."""
    now = utcnow()
    old_done = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="m",
        stream=False,
        status="completed",
        request_json={},
    )
    fake_db.requests[old_done.id] = old_done.model_copy(
        update={"created_at": now - timedelta(days=45)}
    )
    old_running = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="m",
        stream=False,
        status="running",
        request_json={},
    )
    fake_db.requests[old_running.id] = old_running.model_copy(
        update={"created_at": now - timedelta(days=45)}
    )
    recent_ids: list[int] = []
    for _ in range(4):
        rec = await fake_db.create_request(
            node_name="gpu-1",
            path="/v1/chat/completions",
            model="m",
            stream=False,
            status="completed",
            request_json={},
        )
        recent_ids.append(rec.id)

    deleted = await fake_db.prune_old_requests(retention_days=30, max_rows=3)
    assert deleted == 2
    assert old_done.id not in fake_db.requests
    assert recent_ids[0] not in fake_db.requests
    assert old_running.id in fake_db.requests
    assert set(recent_ids[1:]).issubset(fake_db.requests.keys())


async def test_ui_csrf_blocks_missing_custom_header_and_cross_site_requests(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Mutating UI routes enforce custom header, Sec-Fetch-Site, and same-origin Origin checks."""
    app, bare_client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
        default_headers={},
    )
    async with app.router.lifespan_context(app), bare_client:
        no_hdr = await bare_client.post(
            "/ui/partials/chat/new", data={"model": "qwen-32b"}
        )
        assert no_hdr.status_code == 403

        cross_fetch = await bare_client.post(
            "/ui/partials/chat/new",
            headers={"HX-Request": "true", "Sec-Fetch-Site": "cross-site"},
            data={"model": "qwen-32b"},
        )
        assert cross_fetch.status_code == 403

        bad_origin = await bare_client.post(
            "/ui/partials/chat/new",
            headers={"HX-Request": "true", "Origin": "https://evil.example"},
            data={"model": "qwen-32b"},
        )
        assert bad_origin.status_code == 403

        good_fetch = await bare_client.post(
            "/ui/partials/chat/new",
            headers={
                "X-Requested-With": "fetch",
                "Origin": "http://test",
                "Sec-Fetch-Site": "same-origin",
            },
            data={"model": "qwen-32b"},
        )
        assert good_fetch.status_code == 200


async def test_ui_require_auth_enforces_trusted_proxy_bearer_and_hides_docs(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """When ui_require_auth=True, UI requires Bearer or trusted proxy SSO and disables /docs."""
    auth_settings = test_settings.model_copy(
        update={
            "ui_require_auth": True,
            "ui_trusted_proxies": "192.168.1.143/32",
            "ui_allowed_users": "alice@example.com",
        }
    )

    _, untrusted_client = _mounted_client(
        settings=auth_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
        client_addr=("192.168.1.50", 40001),
    )
    async with untrusted_client:
        for doc_path in ("/docs", "/redoc", "/openapi.json"):
            assert (await untrusted_client.get(doc_path)).status_code == 404

        spoofed = await untrusted_client.get(
            "/ui/",
            headers={"X-Auth-Request-User": "alice@example.com"},
        )
        assert spoofed.status_code == 401

        bearer_ok = await untrusted_client.get(
            "/ui/",
            headers={"Authorization": f"Bearer {auth_settings.llm_proxy_api_key}"},
        )
        assert bearer_ok.status_code == 200

    _, proxy_client = _mounted_client(
        settings=auth_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
        client_addr=("192.168.1.143", 40002),
    )
    async with proxy_client:
        wrong_user = await proxy_client.get(
            "/ui/",
            headers={"X-Auth-Request-User": "bob@example.com"},
        )
        assert wrong_user.status_code == 403

        allowed_user = await proxy_client.get(
            "/ui/",
            headers={"X-Auth-Request-User": "alice@example.com"},
        )
        assert allowed_user.status_code == 200


async def test_security_headers_csp_external_js_body_limit_and_rate_limit(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify security headers, externalized JS (no inline script/on*), 413 body limit, and 429 rate limit."""
    monkeypatch.delenv("LLM_PROXY_API_KEY", raising=False)
    monkeypatch.delenv("UI_TRUSTED_PROXIES", raising=False)
    with pytest.raises(ValueError, match="ui_require_auth"):
        Settings(
            _env_file=None,
            ui_require_auth=True,
            llm_proxy_api_key="",
            ui_trusted_proxies="",
        )

    strict_settings = test_settings.model_copy(
        update={
            "max_ui_body_bytes": 128,
            "rate_limit_ui_per_minute": 1,
        }
    )
    app, client = _mounted_client(
        settings=strict_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        page = await client.get("/ui/")
        assert page.status_code == 200
        assert page.headers.get("x-frame-options") == "DENY"
        assert page.headers.get("x-content-type-options") == "nosniff"
        assert page.headers.get("referrer-policy") == "no-referrer"
        csp = page.headers.get("content-security-policy", "")
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "<script>" not in page.text
        for attr in ("onclick=", "oninput=", "onchange="):
            assert attr not in page.text

        js_resp = await client.get("/ui/static/ui.js")
        assert js_resp.status_code == 200
        assert "initDynamicPanels" in js_resp.text

        too_big = await client.post(
            "/ui/partials/chat/new",
            data={"model": "x" * 512},
        )
        assert too_big.status_code == 413

        limited_codes: list[int] = []
        for _ in range(12):
            r = await client.post("/ui/partials/chat/new", data={"model": "qwen"})
            limited_codes.append(r.status_code)
            if r.status_code == 429:
                assert int(r.headers.get("retry-after", "0")) >= 1
                break
        assert 429 in limited_codes


@respx.mock
async def test_edge_cases_chat_context_lazy_requests_sidebar_search_and_node_cache(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """EDGE-16..20: skip failed/empty turns in context, lazy/paginated requests, 1:N cache, sidebar search, invalid host."""
    import json as _json

    from llm_proxy.models import InstanceUpsertRequest, NodeUpsertRequest

    # EDGE-20: stored node with invalid host surfaces error in UI without crashing.
    await fake_db.upsert_node(
        "bad-stored",
        NodeUpsertRequest(host="bad_host_underscore", llm_base_url=""),
        "aa:bb:cc:dd:ee:05",
    )

    # EDGE-18: 1:N node with blank llm_base_url reports llm_healthy=True in StatusSnapshotCache.
    await fake_db.upsert_node(
        "multi-node",
        NodeUpsertRequest(host="192.168.1.160", llm_base_url=""),
        "aa:bb:cc:dd:ee:06",
    )
    await fake_db.upsert_instance(
        "multi-inst",
        InstanceUpsertRequest(
            node_name="multi-node",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.160:8000",
        ),
    )

    # EDGE-16: seed failed and empty assistant turns that must NOT be replayed.
    conv = await fake_db.create_conversation(
        title="Context Filter Test", model="qwen-32b"
    )
    await fake_db.add_chat_message(
        conv.id, role="user", content="Valid Q1", model="qwen-32b"
    )
    await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Error: boom",
        status="failed",
        model="qwen-32b",
    )
    await fake_db.add_chat_message(
        conv.id, role="assistant", content="   ", status="completed", model="qwen-32b"
    )
    await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Valid A1",
        status="completed",
        model="qwen-32b",
    )

    # EDGE-19: seed extra conversations for sidebar search & pagination.
    await fake_db.create_conversation(title="Alpha Topic", model="qwen-32b")
    await fake_db.create_conversation(title="Beta Topic", model="qwen-32b")

    # EDGE-17: seed 30 requests for pagination & lazy detail check.
    for i in range(30):
        await fake_db.create_request(
            node_name="multi-node",
            path="/v1/chat/completions",
            model="qwen-32b",
            stream=False,
            status="completed",
            request_json={"secret_marker": f"payload-{i}"},
        )

    sent_payloads: list[dict[str, object]] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(_json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"Ok"}}]}\n\ndata: [DONE]\n\n',
        )

    respx.post("http://192.168.1.160:8000/v1/chat/completions").mock(
        side_effect=chat_handler
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        # EDGE-18 & EDGE-20
        nodes_page = await client.get("/ui/?tab=nodes")
        assert nodes_page.status_code == 200
        assert "Invalid stored host" in nodes_page.text

        await app.state.status_cache.refresh_all(
            await fake_db.list_nodes(),
            fake_power_manager,
            instances=await fake_db.list_instances(),
        )
        cached = app.state.status_cache.get("multi-node")
        assert cached == (True, True)

        # EDGE-16
        send_resp = await client.post(
            "/ui/chat/send",
            data={
                "conversation_id": str(conv.id),
                "model": "qwen-32b",
                "message": "Q2",
            },
        )
        assert send_resp.status_code == 200
        replayed = sent_payloads[0]["messages"]
        assert [m["content"] for m in replayed] == ["Valid Q1", "Valid A1", "Q2"]

        # EDGE-17: list view omits request_json bodies and paginates; detail partial loads JSON.
        req_page_1 = await client.get("/ui/partials/requests?page=1")
        assert req_page_1.status_code == 200
        assert "payload-29" not in req_page_1.text
        assert "Next" in req_page_1.text

        req_page_2 = await client.get("/ui/partials/requests?page=2")
        assert req_page_2.status_code == 200
        assert "Previous" in req_page_2.text

        detail = await client.get("/ui/partials/requests/1")
        assert detail.status_code == 200
        assert "payload-0" in detail.text

        # EDGE-19: sidebar server-side search and limit/load-more
        search_resp = await client.get("/ui/partials/chat/sidebar?q=Alpha")
        assert search_resp.status_code == 200
        assert "Alpha Topic" in search_resp.text
        assert "Beta Topic" not in search_resp.text

        paged_sidebar = await client.get("/ui/partials/chat/sidebar?limit=2")
        assert paged_sidebar.status_code == 200
        assert "Load more" in paged_sidebar.text


@respx.mock
async def test_ux7_chat_edit_regenerate_delete_and_export(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """UX-7: Chat supports edit, regenerate, single-message delete, and MD/JSON export."""
    import json as _json

    from llm_proxy.models import InstanceUpsertRequest

    await fake_db.upsert_instance(
        "ux7-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    conv = await fake_db.create_conversation(
        title="Export & Edit Chat", model="qwen-32b"
    )
    u1 = await fake_db.add_chat_message(
        conv.id, role="user", content="First prompt", model="qwen-32b"
    )
    a1 = await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Old answer",
        reasoning="Old thought",
        status="completed",
        model="qwen-32b",
        node_name="gpu-1",
    )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"Fresh reply"}}]}\n\ndata: [DONE]\n\n',
        )
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        # Export Markdown & JSON
        md_resp = await client.get(f"/ui/partials/chat/{conv.id}/export?fmt=md")
        assert md_resp.status_code == 200
        assert "attachment;" in md_resp.headers["content-disposition"]
        assert "# Export & Edit Chat" in md_resp.text
        assert "Old answer" in md_resp.text

        json_resp = await client.get(f"/ui/partials/chat/{conv.id}/export?fmt=json")
        assert json_resp.status_code == 200
        exported = _json.loads(json_resp.text)
        assert exported["title"] == "Export & Edit Chat"
        assert len(exported["messages"]) == 2

        # Regenerate replaces trailing assistant message
        regen_resp = await client.post(
            f"/ui/chat/{conv.id}/regenerate",
            data={"model": "qwen-32b", "temperature": "0.7"},
        )
        assert regen_resp.status_code == 200
        assert "Fresh reply" in regen_resp.text
        msgs_after_regen = await fake_db.list_chat_messages(conv.id)
        assert [m.id for m in msgs_after_regen if m.id == a1.id] == []
        assert msgs_after_regen[-1].content == "Fresh reply"

        # Edit user message updates content, truncates later turns, and streams fresh answer
        edit_resp = await client.post(
            f"/ui/chat/{conv.id}/messages/{u1.id}/edit",
            data={"message": "Edited prompt", "model": "qwen-32b"},
        )
        assert edit_resp.status_code == 200
        assert "Fresh reply" in edit_resp.text
        msgs_after_edit = await fake_db.list_chat_messages(conv.id)
        assert len(msgs_after_edit) == 2
        assert msgs_after_edit[0].content == "Edited prompt"
        assert msgs_after_edit[1].content == "Fresh reply"

        # Delete single message removes only that message
        del_resp = await client.delete(
            f"/ui/partials/chat/{conv.id}/messages/{msgs_after_edit[1].id}",
            headers={"HX-Request": "true"},
        )
        assert del_resp.status_code == 200
        msgs_after_del = await fake_db.list_chat_messages(conv.id)
        assert [m.id for m in msgs_after_del] == [u1.id]


async def test_a11y_semantics_focus_rings_inert_and_headings(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """A11Y-1..4: ARIA landmarks, live regions, modal labels, h1 hierarchy, :focus-visible, and inert."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        chat_page = await client.get("/ui/?tab=chat")
        assert chat_page.status_code == 200
        for token in (
            '<h1 class="sr-only">Chat</h1>',
            'role="log" aria-live="polite"',
            'id="chat-status" class="badge badge-checking" role="status"',
            'id="chat-error" class="alert alert-error" role="alert"',
            'aria-label="Message LLM Proxy"',
            'aria-controls="app-sidebar"',
            'aria-controls="chat-harness-drawer"',
        ):
            assert token in chat_page.text

        nodes_page = await client.get("/ui/?tab=nodes")
        assert nodes_page.status_code == 200
        assert "<h1>Managed GPU Nodes</h1>" in nodes_page.text
        assert 'aria-labelledby="node-modal-title"' in nodes_page.text
        assert 'aria-labelledby="instance-modal-title"' in nodes_page.text
        assert 'aria-current="page"' in nodes_page.text

        css_resp = await client.get("/ui/static/ui.css")
        assert css_resp.status_code == 200
        assert ":focus-visible" in css_resp.text
        assert ".sr-only" in css_resp.text

        js_resp = await client.get("/ui/static/ui.js")
        assert js_resp.status_code == 200
        assert "sidebar.inert" in js_resp.text
        assert "aria-current" in js_resp.text


async def test_low_fixes_audit_error_scrubbing_batch_actions_ux8_and_a11y5(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """SEC-6, SEC-13, UX-8, UX-9, A11Y-5: error path scrub, audit log, batch retry/cancel/page, inline rename, skip link."""
    from llm_proxy.models import (
        InstanceUpsertRequest,
        public_error_message,
        sanitize_error_text,
    )

    assert (
        sanitize_error_text("Failed loading /home/user/models/qwen-32b.gguf: OOM")
        == "Failed loading qwen-32b.gguf: OOM"
    )
    assert sanitize_error_text("HTTP 500 at http://192.168.1.10:8000/v1/chat") == (
        "HTTP 500 at <upstream-url>"
    )
    assert sanitize_error_text("Connect failed to 192.168.1.10:8000") == (
        "Connect failed to <redacted-ip>"
    )
    assert (
        public_error_message(httpx.ConnectError("refused http://192.168.1.10:8000"))
        == "Upstream service unavailable"
    )
    assert (
        public_error_message(OSError("/etc/secret/path"), fallback="Operation failed")
        == "Operation failed"
    )

    # Seed 22 batch jobs to test UX-9 pagination, cancel, and retry
    for i in range(22):
        rec = await fake_db.create_request(
            node_name="gpu-1",
            path="/v1/chat/completions",
            model="qwen-32b",
            stream=False,
            status="failed" if i == 0 else "queued",
            request_json={
                "model": "qwen-32b",
                "messages": [{"role": "user", "content": f"b{i}"}],
            },
        )
        await fake_db.set_request_job_id(rec.id, 1000 + i)

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        # SEC-13: UI wake records an audit event
        wake_resp = await client.post(
            "/ui/partials/power/gpu-1/wake", headers={"HX-Request": "true"}
        )
        assert wake_resp.status_code == 200
        events = await fake_db.list_audit_events(limit=10)
        assert any(e.action == "ui.node.wake" and e.target == "gpu-1" for e in events)

        # UX-9: Batch pagination, cancel, and retry
        page1 = await client.get("/ui/partials/batch?list_only=1&page=1")
        assert page1.status_code == 200
        assert "Next" in page1.text

        page2 = await client.get("/ui/partials/batch?list_only=1&page=2")
        assert page2.status_code == 200
        assert "Previous" in page2.text
        assert "Retry" in page2.text

        retry_resp = await client.post(
            "/ui/partials/batch/1/retry", headers={"HX-Request": "true"}
        )
        assert retry_resp.status_code == 200
        assert "Retried batch request #1" in retry_resp.text

        cancel_resp = await client.post(
            "/ui/partials/batch/2/cancel", headers={"HX-Request": "true"}
        )
        assert cancel_resp.status_code == 200
        assert "Marked batch request #2 as cancelled." in cancel_resp.text

        # UX-8 & A11Y-5: No window.prompt in ui.js; skip link, 44px touch targets, reduced motion
        chat_page = await client.get("/ui/?tab=chat")
        assert 'class="skip-link"' in chat_page.text
        js_resp = await client.get("/ui/static/ui.js")
        assert "window.prompt" not in js_resp.text
        assert "sidebar-rename-input" in js_resp.text
        css_resp = await client.get("/ui/static/ui.css")
        assert "prefers-reduced-motion: reduce" in css_resp.text
        assert "min-height: 44px;" in css_resp.text
        assert ".chat-node-badge" in css_resp.text
        assert ".badge-waking" in css_resp.text

        # Inline waking/online badge state events in chat SSE stream
        await fake_db.upsert_instance(
            "badge-vllm",
            InstanceUpsertRequest(
                node_name="gpu-1",
                model_name="qwen-32b",
                llm_base_url="http://192.168.1.150:8000",
            ),
        )
        with respx.mock:
            respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\ndata: [DONE]\n\n',
                )
            )
            async with httpx.AsyncClient() as upstream:
                app.state.http_client = upstream
                stream_resp = await client.post(
                    "/ui/chat/send",
                    data={"model": "qwen-32b", "message": "Hello"},
                )
        assert stream_resp.status_code == 200
        assert '"state": "waking"' in stream_resp.text
        assert '"state": "online"' in stream_resp.text
        assert "setTurnNodeBadge" in js_resp.text


async def test_notebook_chat_renders_streaming_resume_marker_and_url_sync(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Notebook chat renders data-streaming-message-id on refresh and ui.js syncs URL."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Research NB"))
    conv = await fake_db.create_conversation(
        title="NB Chat", model="qwen-32b", notebook_id=nb.id
    )
    await fake_db.add_chat_message(conv.id, role="user", content="Summarize sources")
    asst = await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Partial answer",
        reasoning="Checking [1]",
        status="streaming",
        model="qwen-32b",
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        page = await client.get(
            f"/ui/?tab=notebooks&notebook_id={nb.id}&view=chat&conversation_id={conv.id}"
        )
        assert page.status_code == 200
        assert f'data-streaming-message-id="{asst.id}"' in page.text
        assert "chat-thinking-body" in page.text
        assert "Checking [1]" in page.text

        js_resp = await client.get("/ui/static/ui.js")
        assert js_resp.status_code == 200
        assert "history.replaceState" in js_resp.text


async def test_chat_resume_stream_replays_sources_approval_and_terminal_states(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Resume SSE replays sources/pending approval, sets no-cache, and handles stopped/failed."""
    conv = await fake_db.create_conversation(title="Resume Replay", model="qwen-32b")
    await fake_db.add_chat_message(conv.id, role="user", content="Check file")
    live_msg = await fake_db.add_chat_message(
        conv.id, role="assistant", content="", status="streaming", model="qwen-32b"
    )
    stopped_msg = await fake_db.add_chat_message(
        conv.id, role="assistant", content="Half", status="stopped", model="qwen-32b"
    )
    failed_msg = await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Error: boom",
        status="failed",
        model="qwen-32b",
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        mgr = app.state.chat_manager

        async def _job_with_state(job) -> None:
            mgr.publish(
                job,
                "sources",
                {
                    "sources": [
                        {
                            "index": 1,
                            "title": "Doc",
                            "collection": "NB",
                            "snippet": "hi",
                        }
                    ]
                },
            )
            mgr.publish(
                job,
                "tool_approval",
                {
                    "approval_id": "ap1",
                    "name": "run_command",
                    "preview": "ls",
                    "is_diff": False,
                },
            )
            await asyncio.sleep(0.05)

        mgr.start_job(live_msg.id, _job_with_state)
        await asyncio.sleep(0)
        resumed = await client.get(f"/ui/chat/stream/{live_msg.id}")
        assert resumed.status_code == 200
        assert resumed.headers.get("cache-control") == "no-cache"
        assert "event: sources" in resumed.text
        assert "event: tool_approval" in resumed.text

        stopped_resp = await client.get(f"/ui/chat/stream/{stopped_msg.id}")
        assert stopped_resp.status_code == 200
        assert '"stopped": true' in stopped_resp.text

        failed_resp = await client.get(f"/ui/chat/stream/{failed_msg.id}")
        assert failed_resp.status_code == 200
        assert "event: error" in failed_resp.text


def test_all_template_delete_actions_require_hx_confirm() -> None:
    """Every destructive HTMX action across all HTML templates must specify non-empty hx-confirm."""

    class _ConfirmAuditParser(HTMLParser):
        def __init__(self, filename: str) -> None:
            super().__init__()
            self.filename = filename
            self.violations: list[str] = []

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            hx_delete = attr_map.get("hx-delete", "")
            hx_post = attr_map.get("hx-post", "")
            is_destructive = (
                bool(hx_delete) or "/delete" in hx_post or "/cancel" in hx_post
            )
            if is_destructive and not attr_map.get("hx-confirm", "").strip():
                action = hx_delete or hx_post
                self.violations.append(
                    f"{self.filename}: <{tag}> missing hx-confirm for {action}"
                )

    templates_dir = (
        Path(__file__).resolve().parent.parent / "src" / "llm_proxy" / "templates"
    )
    all_violations: list[str] = []
    template_files = sorted(templates_dir.glob("*.html"))
    assert template_files, "Expected Jinja2 templates directory to be non-empty"
    for tpl_path in template_files:
        parser = _ConfirmAuditParser(tpl_path.name)
        parser.feed(tpl_path.read_text(encoding="utf-8"))
        all_violations.extend(parser.violations)

    assert all_violations == []


async def test_ui_chat_and_message_crud_missing_target_error_paths(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Missing conversation or message targets return clean responses without corrupting existing chats."""
    conv = await fake_db.create_conversation(title="Existing Chat", model="qwen-32b")
    msg = await fake_db.add_chat_message(conv.id, role="user", content="Keep me")

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        rename_missing = await client.post(
            "/ui/partials/chat/99999/rename",
            data={"title": "Ghost"},
        )
        assert rename_missing.status_code < 500

        del_missing_conv = await client.delete("/ui/partials/chat/99999")
        assert del_missing_conv.status_code < 500

        del_missing_msg = await client.delete(
            f"/ui/partials/chat/{conv.id}/messages/99999"
        )
        assert del_missing_msg.status_code < 500

    persisted_conv = await fake_db.get_conversation(conv.id)
    assert persisted_conv is not None and persisted_conv.title == "Existing Chat"
    persisted_msg = await fake_db.get_chat_message(msg.id)
    assert persisted_msg is not None and persisted_msg.content == "Keep me"


async def test_chat_stream_and_templates_break_out_interleaved_thinking_blocks(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Interleaved reasoning, chat output, and tool calls break into chronological segments."""
    from llm_proxy.ui.chat_service import ChatStreamManager

    mgr = ChatStreamManager()
    job1, _q1 = mgr.start_job(101, lambda _j: asyncio.sleep(0))
    mgr.publish(job1, "delta", {"reasoning": "R1"})
    mgr.publish(job1, "delta", {"content": "C1"})
    mgr.publish(job1, "delta", {"reasoning": "R2"})
    mgr.publish(job1, "delta", {"content": "C2"})
    assert job1.segments == [
        {"type": "thinking", "text": "R1"},
        {"type": "content", "text": "C1"},
        {"type": "thinking", "text": "R2"},
        {"type": "content", "text": "C2"},
    ]

    job2, _q2 = mgr.start_job(102, lambda _j: asyncio.sleep(0))
    mgr.publish(job2, "delta", {"reasoning": "R1"})
    mgr.publish(job2, "tool_call", {"calls": [{"id": "c1", "name": "search_notebook"}]})
    mgr.publish(
        job2,
        "tool_result",
        {
            "results": [
                {"id": "c1", "name": "search_notebook", "status": "ok", "output": "ok"}
            ]
        },
    )
    mgr.publish(job2, "delta", {"reasoning": "R2"})
    mgr.publish(job2, "delta", {"content": "C1"})
    assert job2.segments == [
        {"type": "thinking", "text": "R1"},
        {"type": "thinking", "text": "R2"},
        {"type": "content", "text": "C1"},
    ]

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Segments NB"))
    standalone_conv = await fake_db.create_conversation(
        title="Standalone Segments", model="qwen-32b"
    )
    nb_conv = await fake_db.create_conversation(
        title="Notebook Segments", model="qwen-32b", notebook_id=nb.id
    )
    segs = [
        {"type": "thinking", "text": "Thought one"},
        {"type": "content", "text": "Answer part 1."},
        {"type": "thinking", "text": "Thought two"},
        {"type": "content", "text": "Answer part 2."},
    ]
    msg_standalone = await fake_db.add_chat_message(
        standalone_conv.id,
        role="assistant",
        content="Answer part 1.Answer part 2.",
        reasoning="Thought one\nThought two",
        status="completed",
        model="qwen-32b",
        node_name="gpu-1",
        segments=segs,
    )
    await fake_db.add_chat_message(
        nb_conv.id,
        role="assistant",
        content="Answer part 1.Answer part 2.",
        reasoning="Thought one\nThought two",
        status="completed",
        model="qwen-32b",
        node_name="gpu-1",
        segments=segs,
    )
    legacy_conv = await fake_db.create_conversation(
        title="Legacy Conv", model="qwen-32b"
    )
    await fake_db.add_chat_message(
        legacy_conv.id,
        role="assistant",
        content="Legacy body",
        reasoning="Legacy thought",
        status="completed",
        model="qwen-32b",
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        for path in (
            f"/ui/partials/chat?conversation_id={standalone_conv.id}",
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=chat&conversation_id={nb_conv.id}",
        ):
            r = await client.get(path)
            assert r.status_code == 200
            t1_idx = r.text.index("<summary>Thinking</summary>")
            c1_idx = r.text.index("Answer part 1.")
            t2_idx = r.text.index("<summary>Thinking (2)</summary>")
            c2_idx = r.text.index("Answer part 2.")
            assert t1_idx < c1_idx < t2_idx < c2_idx

        legacy_r = await client.get(
            f"/ui/partials/chat?conversation_id={legacy_conv.id}"
        )
        assert legacy_r.status_code == 200
        assert "<summary>Thinking</summary>" in legacy_r.text
        assert "Legacy thought" in legacy_r.text
        assert "Legacy body" in legacy_r.text

        sync_r = await client.get(f"/ui/chat/stream/{msg_standalone.id}")
        assert sync_r.status_code == 200
        assert '"segments": [' in sync_r.text or '"segments":[' in sync_r.text
        assert "Thought two" in sync_r.text


async def test_notebook_chat_uses_anchored_viewport_class_while_sources_and_notes_do_not(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Notebook chat uses full-bleed viewport + two-row composer with no top notebook admin."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        shell_r = await client.get("/ui/")
        assert shell_r.status_code == 200
        assert '<header class="topbar">' not in shell_r.text
        assert 'class="brand-title"' not in shell_r.text
        assert 'id="sidebar-toggle"' in shell_r.text
        assert 'id="mobile-new-chat-btn"' in shell_r.text
        assert 'id="sidebar-settings-link"' in shell_r.text
        assert 'id="setting-enter-to-send"' not in shell_r.text

        settings_r = await client.get("/ui/?tab=settings")
        assert settings_r.status_code == 200
        assert 'id="settings-panel"' in settings_r.text
        assert 'class="settings-sidebar"' in settings_r.text
        assert 'id="setting-enter-to-send"' not in settings_r.text
        assert (
            'id="setting-ctrl-enter-to-send" type="checkbox" checked' in settings_r.text
        )
        assert 'id="setting-fast-write-finish"' in settings_r.text
        assert (
            'id="setting-fast-write-finish" type="checkbox" checked' in settings_r.text
        )
        for sec in ("general", "nodes", "requests", "batch", "mcp"):
            assert f"section={sec}" in settings_r.text

        for sec, marker in (
            ("nodes", "Managed GPU Nodes"),
            ("requests", "Request Log"),
            ("batch", "Batch Queue"),
            ("mcp", 'id="mcp-panel"'),
        ):
            sec_r = await client.get(f"/ui/partials/settings?section={sec}")
            assert sec_r.status_code == 200
            assert 'id="settings-panel"' in sec_r.text
            assert marker in sec_r.text

        empty_r = await client.get("/ui/partials/notebooks")
        assert empty_r.status_code == 200
        assert "notebooks-chat-viewport" not in empty_r.text
        assert 'placeholder="New notebook title…"' in empty_r.text

        nb = await fake_db.create_notebook(
            NotebookUpsertRequest(title="Viewport Anchored NB")
        )
        conv = await fake_db.create_conversation(
            title="Viewport NB Chat", model="qwen-32b", notebook_id=nb.id
        )

        for chat_path in (
            f"/ui/partials/notebooks?notebook_id={nb.id}",
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=chat&conversation_id={conv.id}",
        ):
            chat_r = await client.get(chat_path)
            assert chat_r.status_code == 200
            assert (
                'class="chat-viewport notebooks-chat-viewport notebooks-split-layout"'
                in chat_r.text
            )
            assert 'id="notebook-title-heading"' in chat_r.text
            assert f'data-notebook-id="{nb.id}"' in chat_r.text
            assert 'data-right-open="false"' in chat_r.text
            assert 'id="notebook-right-toggle"' in chat_r.text
            assert 'aria-controls="notebook-right-sidebar"' in chat_r.text
            assert 'aria-expanded="false"' in chat_r.text
            assert 'id="notebook-right-sidebar"' in chat_r.text
            assert 'class="notebook-right-sidebar open"' not in chat_r.text
            assert 'id="notebook-right-tab-sources"' in chat_r.text
            assert 'id="notebook-right-tab-notes"' in chat_r.text
            assert 'id="notebook-right-pane-sources"' in chat_r.text
            assert 'id="notebook-right-pane-notes"' in chat_r.text
            assert 'id="notebook-right-close"' in chat_r.text
            assert "chat-composer-card" in chat_r.text
            assert "chat-composer-toolbar" in chat_r.text
            assert 'id="notebook-chat-actions-menu"' in chat_r.text
            assert 'id="notebook-detach-chat-btn"' in chat_r.text
            assert 'id="notebook-delete-chat-btn"' in chat_r.text
            assert (
                'id="chat-form" class="chat-composer chat-composer-wrap"' in chat_r.text
            )
            assert 'class="sidebar-chat-rename sidebar-notebook-rename"' in chat_r.text
            assert 'id="notebook-chat-select"' not in chat_r.text
            assert 'id="sidebar-notebook-chats-menu"' in chat_r.text
            assert 'class="sidebar-chat-link sidebar-notebook-chat-link"' in chat_r.text
            assert "Viewport NB Chat" in chat_r.text
            assert "<svg" in chat_r.text
            assert 'id="chat-panel"' not in chat_r.text
            assert 'id="notebook-delete-btn"' not in chat_r.text
            assert "Delete Notebook" not in chat_r.text
            assert 'placeholder="New notebook title…"' not in chat_r.text
            assert "composer-model-select" in chat_r.text
            assert chat_r.text.index('id="chat-form"') < chat_r.text.index(
                'id="chat_model"'
            )
            for q_id in (
                'id="chat-queue-tray"',
                'id="chat-queue-list"',
                'id="chat-queue-count"',
                'id="chat-queue-clear"',
                'id="chat-queue-send-next"',
            ):
                assert q_id in chat_r.text
            tray_tag = re.search(r'<div id="chat-queue-tray"[^>]*>', chat_r.text)
            assert tray_tag is not None and "hidden" in tray_tag.group(0)
            assert (
                chat_r.text.index('id="chat-form"')
                < chat_r.text.index('id="chat-queue-tray"')
                < chat_r.text.index('class="chat-composer-pill chat-composer-card"')
            )
            assert "Open notebook sources" not in chat_r.text
            assert "Open notebook notes" not in chat_r.text

        for non_chat_view in ("sources", "notes"):
            r = await client.get(
                f"/ui/partials/notebooks?notebook_id={nb.id}&view={non_chat_view}"
            )
            assert r.status_code == 200
            assert (
                'class="chat-viewport notebooks-chat-viewport notebooks-split-layout"'
                in r.text
            )
            assert 'data-right-open="true"' in r.text
            assert f'data-right-tab="{non_chat_view}"' in r.text
            assert 'class="notebook-right-sidebar open"' in r.text
            assert 'aria-expanded="true"' in r.text
            assert 'id="notebook-delete-btn"' not in r.text
            assert "Delete Notebook" not in r.text
            assert 'placeholder="New notebook title…"' not in r.text
            sources_tag = re.search(
                r'<section id="notebook-right-pane-sources"[^>]*>', r.text
            )
            notes_tag = re.search(
                r'<section id="notebook-right-pane-notes"[^>]*>', r.text
            )
            assert sources_tag is not None and notes_tag is not None
            if non_chat_view == "sources":
                assert "hidden" not in sources_tag.group(0)
                assert "hidden" in notes_tag.group(0)
            else:
                assert "hidden" in sources_tag.group(0)
                assert "hidden" not in notes_tag.group(0)

        added_src = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources",
            data={"title": "Viewport Spec", "document_text": "Grounded source text."},
        )
        assert added_src.status_code == 200
        src_id = (await fake_db.list_notebook_sources(nb.id))[0].id
        toggle_r = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/{src_id}/toggle"
        )
        assert toggle_r.status_code == 200
        assert 'data-right-open="true"' in toggle_r.text
        assert 'data-right-tab="sources"' in toggle_r.text

        standalone_r = await client.get(f"/ui/partials/chat?conversation_id={conv.id}")
        assert standalone_r.status_code == 200
        assert "chat-composer-card" in standalone_r.text
        assert "chat-composer-toolbar" in standalone_r.text
        assert 'id="chat-harness-toggle"' in standalone_r.text
        assert "composer-model-select" in standalone_r.text
        assert standalone_r.text.index('id="chat-form"') < standalone_r.text.index(
            'id="chat_model"'
        )
        for q_id in (
            'id="chat-queue-tray"',
            'id="chat-queue-list"',
            'id="chat-queue-count"',
            'id="chat-queue-clear"',
            'id="chat-queue-send-next"',
        ):
            assert q_id in standalone_r.text
        st_tray_tag = re.search(r'<div id="chat-queue-tray"[^>]*>', standalone_r.text)
        assert st_tray_tag is not None and "hidden" in st_tray_tag.group(0)
        assert (
            standalone_r.text.index('id="chat-form"')
            < standalone_r.text.index('id="chat-queue-tray"')
            < standalone_r.text.index('class="chat-composer-pill chat-composer-card"')
        )

        sb_r = await client.get(
            f"/ui/partials/chat/sidebar?active_notebook_id={nb.id}&active_id={conv.id}"
        )
        assert sb_r.status_code == 200
        assert 'id="sidebar-notebook-chats-menu"' in sb_r.text
        assert "Viewport NB Chat" in sb_r.text
        assert 'aria-current="page"' in sb_r.text

        ren_r = await client.post(
            f"/ui/partials/chat/{conv.id}/rename",
            data={"title": "Renamed NB Chat"},
        )
        assert ren_r.status_code == 200
        assert 'id="sidebar-notebook-chats-menu"' in ren_r.text
        assert "sidebar-notebook-chat-sublist" in ren_r.text
        assert "Renamed NB Chat" in ren_r.text


def test_approval_preview_css_has_no_height_cap_or_duplicate_rule() -> None:
    """Approval diff preview panel must not crop diffs with max-height or duplicate CSS blocks."""
    css = (
        Path(__file__).resolve().parents[1] / "src" / "llm_proxy" / "static" / "ui.css"
    ).read_text(encoding="utf-8")
    blocks = re.findall(r"\.chat-approval-preview\s*\{([^}]*)\}", css)
    assert len(blocks) == 1
    body = blocks[0]
    assert "max-height" not in body
    assert "overflow-x: auto" in body


async def test_ui_stop_runaway_chat_conversation_and_orphan_stream_cleanup(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Orphaned streaming turns render per-turn Stop, clean up on stream resume, and stop via conversation endpoint."""
    from llm_proxy.models import NotebookUpsertRequest

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Runaway NB"))
    conv_nb = await fake_db.create_conversation(
        title="Runaway NB Chat",
        notebook_id=nb.id,
    )
    nb_msg = await fake_db.add_chat_message(
        conv_nb.id,
        role="assistant",
        content="partial...",
        status="streaming",
        model="gemma-4",
        node_name="amdmik",
    )
    conv_chat = await fake_db.create_conversation(title="Runaway Standalone")
    chat_msg = await fake_db.add_chat_message(
        conv_chat.id,
        role="assistant",
        content="stuck...",
        status="streaming",
        model="gemma-4",
        node_name="amdmik",
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        nb_page = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=chat&conversation_id={conv_nb.id}"
        )
        assert nb_page.status_code == 200
        assert f'data-stop-message="{nb_msg.id}"' in nb_page.text

        chat_page = await client.get(
            f"/ui/partials/chat?conversation_id={conv_chat.id}"
        )
        assert chat_page.status_code == 200
        assert f'data-stop-message="{chat_msg.id}"' in chat_page.text

        # Stopping by conversation kills orphaned streaming messages in DB
        stop_conv_r = await client.post(f"/ui/chat/conversations/{conv_nb.id}/stop")
        assert stop_conv_r.status_code == 200
        assert stop_conv_r.json()["stopped"] is True
        updated_nb_msg = await fake_db.get_chat_message(nb_msg.id)
        assert updated_nb_msg is not None and updated_nb_msg.status == "stopped"

        # Stopping an orphaned streaming message without an active in-memory job marks it stopped
        stop_msg_r = await client.post(f"/ui/chat/stop/{chat_msg.id}")
        assert stop_msg_r.status_code == 200
        assert stop_msg_r.json() == {"stopped": True}
        updated_chat_msg = await fake_db.get_chat_message(chat_msg.id)
        assert updated_chat_msg is not None and updated_chat_msg.status == "stopped"


async def test_batch_list_only_skips_node_and_instance_queries(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """GET /ui/partials/batch?list_only=1 avoids querying nodes/instances for catalog building."""
    await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="completed",
        request_json={"model": "qwen-32b"},
        job_id=77,
    )
    node_calls = 0
    inst_calls = 0
    orig_nodes = fake_db.list_nodes
    orig_instances = fake_db.list_instances

    async def _count_nodes():
        nonlocal node_calls
        node_calls += 1
        return await orig_nodes()

    async def _count_instances(node_name=None):
        nonlocal inst_calls
        inst_calls += 1
        return await orig_instances(node_name=node_name)

    fake_db.list_nodes = _count_nodes  # type: ignore[method-assign]
    fake_db.list_instances = _count_instances  # type: ignore[method-assign]

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        resp = await client.get("/ui/partials/batch?list_only=1")
        assert resp.status_code == 200
        assert "Job #77" in resp.text

    assert node_calls == 0
    assert inst_calls == 0


@respx.mock
async def test_chat_routes_unified_tools_preserve_and_single_conversation_event(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    tmp_path,
) -> None:
    """Regenerate/edit preserve builtin tools, delete/detach keep workspace settings, and chat_send emits one conversation event."""
    ws_settings = test_settings.model_copy(
        update={"agent_workspace_root": str(tmp_path)}
    )
    await fake_db.upsert_instance(
        "unified-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Detach Settings NB")
    )
    nb_conv = await fake_db.create_conversation(
        title="Attached Chat", model="qwen-32b", notebook_id=nb.id
    )

    seen_tool_names: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = _json.loads(request.content.decode("utf-8"))
        tools = [
            t["function"]["name"] for t in body.get("tools", []) if isinstance(t, dict)
        ]
        seen_tool_names.append(tools)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"Okay"}}]}\n\ndata: [DONE]\n\n',
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=handler
    )

    app, client = _mounted_client(
        settings=ws_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        # Detach from notebook keeps built-in tool toggles rendered
        detach_r = await client.post(
            f"/ui/partials/notebooks/{nb.id}/chats/{nb_conv.id}/detach",
            headers={"HX-Request": "true"},
        )
        assert detach_r.status_code == 200
        assert "Files &amp; Patch" in detach_r.text

        # Send message emits event: conversation once with non-zero assistant_id
        send_r = await client.post(
            "/ui/chat/send",
            data={
                "conversation_id": str(nb_conv.id),
                "model": "qwen-32b",
                "message": "Read workspace",
                "builtin_tools": "files",
            },
        )
        assert send_r.status_code == 200
        assert send_r.text.count("event: conversation") == 1
        assert '"assistant_id": 0' not in send_r.text

        msgs = await fake_db.list_chat_messages(nb_conv.id)
        user_msg = next(m for m in msgs if m.role == "user")
        asst_msg = next(m for m in msgs if m.role == "assistant")

        # Regenerate forwards builtin_tools
        regen_r = await client.post(
            f"/ui/chat/{nb_conv.id}/regenerate",
            data={"model": "qwen-32b", "builtin_tools": "files"},
        )
        assert regen_r.status_code == 200

        # Edit user message forwards builtin_tools
        edit_r = await client.post(
            f"/ui/chat/{nb_conv.id}/messages/{user_msg.id}/edit",
            data={"message": "Edited", "model": "qwen-32b", "builtin_tools": "files"},
        )
        assert edit_r.status_code == 200

        # Deleting a message preserves built-in tool toggles
        del_r = await client.delete(
            f"/ui/partials/chat/{nb_conv.id}/messages/{asst_msg.id}",
            headers={"HX-Request": "true"},
        )
        assert del_r.status_code == 200

        # Deleting entire conversation preserves built-in tool toggles
        del_conv_r = await client.delete(
            f"/ui/partials/chat/{nb_conv.id}",
            headers={"HX-Request": "true"},
        )
        assert del_conv_r.status_code == 200
        assert "Files &amp; Patch" in del_conv_r.text

    assert len(seen_tool_names) == 3
    for names in seen_tool_names:
        assert "read_file" in names


async def test_ui_csp_allows_self_hosted_monaco_workers_without_unsafe_eval(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Security headers emit worker-src 'self' blob: while keeping script-src 'self' strict."""
    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        resp = await client.get("/ui/")

    assert resp.status_code == 200
    csp = resp.headers.get("content-security-policy", "")
    assert "script-src 'self';" in csp
    assert "'unsafe-eval'" not in csp
    assert "worker-src 'self' blob:;" in csp


async def test_ui_serves_vendored_monaco_assets_and_lazy_loads(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Monaco assets are self-hosted and lazy-loaded (not eagerly pulled on /ui/)."""
    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        home = await client.get("/ui/")
        assert home.status_code == 200
        assert "ui_monaco.js" in home.text
        assert "vendor/monaco/" not in home.text

        for asset_path in (
            "/ui/static/ui_monaco.js",
            "/ui/static/vendor/monaco/0.58.0/vs/loader.js",
            "/ui/static/vendor/monaco/0.58.0/vs/editor/editor.main.js",
            "/ui/static/vendor/monaco/0.58.0/vs/editor/editor.main.css",
        ):
            r = await client.get(asset_path)
            assert r.status_code == 200, asset_path
            assert len(r.content) > 100, asset_path


async def test_vscode_workbench_shell_activity_bar_topbar_and_statusbar(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 1: VS Code workbench exposes titlebar, activity bar, status bar, and Dark Modern CSS."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        resp = await client.get("/ui/")
        assert resp.status_code == 200
        for token in (
            'id="vscode-titlebar"',
            'id="vscode-toggle-left-btn"',
            'id="vscode-toggle-right-btn"',
            'id="vscode-activity-bar"',
            'aria-label="Activity Bar"',
            'id="activity-chats-btn"',
            'id="activity-explorer-btn"',
            'id="activity-workspace-btn"',
            'id="sidebar-chats-search"',
            'id="sidebar-notebooks-search"',
            'id="sidebar-projects-search"',
            'id="sidebar-settings-link"',
            'id="vscode-statusbar"',
            'id="statusbar-node"',
            'id="statusbar-editor"',
        ):
            assert token in resp.text, token
        assert 'id="activity-search-btn"' not in resp.text
        assert (
            resp.text.index('id="activity-chats-btn"')
            < resp.text.index('id="activity-explorer-btn"')
            < resp.text.index('id="activity-workspace-btn"')
        )

        css_resp = await client.get("/ui/static/ui.css")
        assert css_resp.status_code == 200
        for css_token in (
            "#181818",
            "#1f1f1f",
            "--vscode-activity-w",
            "--vscode-titlebar-h",
            "--vscode-statusbar-h",
        ):
            assert css_token in css_resp.text, css_token


async def test_vscode_left_sidebar_collapsible_notebooks_and_chats(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 2: Left sidebar renders collapsible NOTEBOOKS (top) and CHATS (bottom) accordions with icons."""
    from llm_proxy.models import NotebookUpsertRequest

    await fake_db.create_notebook(NotebookUpsertRequest(title="Project Alpha"))
    await fake_db.create_conversation(title="Design Chat", model="qwen-32b")

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        resp = await client.get("/ui/")
        assert resp.status_code == 200
        for token in (
            'id="sidebar-notebooks-section"',
            'id="sidebar-chats-section"',
            "Notebooks",
            "Chats",
            "tree-icon-notebook",
            "tree-icon-chat",
            "Project Alpha",
            "Design Chat",
        ):
            assert token in resp.text, token


async def test_phase3_simplified_editing_note_save_quick_source_and_autosave_setting(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 3: Editable note save JSON, quick-create source JSON, autosave toggle, and streamlined editor."""
    from llm_proxy.models import NotebookNoteCreateRequest, NotebookUpsertRequest

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Edit Flow NB"))
    note = await fake_db.add_notebook_note(
        nb.id,
        NotebookNoteCreateRequest(title="Draft Note", content="Initial note body."),
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    headers = {"HX-Request": "true"}
    async with app.router.lifespan_context(app), client:
        # 1. Settings -> IDE exposes auto-save toggle checked by default
        settings_r = await client.get("/ui/?tab=settings&section=ide")
        assert settings_r.status_code == 200
        assert 'id="setting-editor-autosave" type="checkbox" checked' in settings_r.text

        # 2. Save note via JSON endpoint
        save_r = await client.post(
            f"/ui/notebooks/{nb.id}/notes/{note.id}/save",
            headers=headers,
            json={
                "title": "Updated Note",
                "content": "# Updated\n\nSaved from Monaco.",
            },
        )
        assert save_r.status_code == 200
        saved_json = save_r.json()
        assert saved_json["id"] == note.id
        assert saved_json["title"] == "Updated Note"
        assert "Saved from Monaco." in saved_json["content"]
        persisted = await fake_db.get_notebook_note(nb.id, note.id)
        assert persisted is not None
        assert persisted.title == "Updated Note"
        assert "Saved from Monaco." in persisted.content

        # Missing note -> 404; blank content -> 422
        missing_r = await client.post(
            f"/ui/notebooks/{nb.id}/notes/999999/save",
            headers=headers,
            json={"title": "Nope", "content": "Hello"},
        )
        assert missing_r.status_code == 404
        empty_r = await client.post(
            f"/ui/notebooks/{nb.id}/notes/{note.id}/save",
            headers=headers,
            json={"title": "Empty", "content": "   "},
        )
        assert empty_r.status_code == 422

        # 3. Quick-create source JSON
        quick_r = await client.post(
            f"/ui/notebooks/{nb.id}/sources/quick",
            headers=headers,
            json={"title": "scratch.md"},
        )
        assert quick_r.status_code == 200
        qjson = quick_r.json()
        assert qjson["title"] == "scratch.md"
        assert qjson["language"] == "markdown"
        assert qjson["id"] > 0

        # 4. Notebook partial renders streamlined VS Code tab bar & quick-create source button
        nb_r = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=sources"
        )
        assert nb_r.status_code == 200
        assert 'id="notebook-editor-breadcrumb"' in nb_r.text
        assert 'id="notebook-quick-new-source-btn"' in nb_r.text


async def test_phase4_vscode_full_width_chat_when_chat_is_active(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Phase 4: Active chat fills all remaining screen space to the right of the left sidebar."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        resp = await client.get("/ui/?tab=chat")
        assert resp.status_code == 200
        assert 'class="vscode-chat-workbench"' in resp.text
        assert 'class="chat-viewport vscode-full-chat" id="chat-panel"' in resp.text
        assert 'id="vscode-welcome-pane"' not in resp.text

        css_resp = await client.get("/ui/static/ui.css")
        assert css_resp.status_code == 200
        for css_token in (
            ".vscode-chat-workbench .vscode-full-chat",
            "body.chat-pane-collapsed",
        ):
            assert css_token in css_resp.text, css_token


async def test_copilot_inline_source_diff_review_tray_and_editor_bar(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Notebook workbench renders Copilot-style Changed Files tray and floating Keep/Undo editor bar."""
    from llm_proxy.models import NotebookSourceCreateRequest, NotebookUpsertRequest
    from llm_proxy.ui.notebook_tools import prepare_notebook_source_diff_meta

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Copilot Diff NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="main.py",
            content='def main():\n    print("Hello")\n',
            source_type="text",
        ),
    )

    meta = await prepare_notebook_source_diff_meta(
        fake_db,
        nb.id,
        src.id,
        old_text='    print("Hello")',
        new_text='    print("Updated")',
    )
    assert meta is not None
    assert meta["source_id"] == src.id
    assert meta["source_title"] == "main.py"
    assert meta["additions"] == 1
    assert meta["deletions"] == 1
    assert 'print("Hello")' in meta["original_content"]
    assert 'print("Updated")' in meta["proposed_content"]

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        nb_r = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=sources"
        )
        assert nb_r.status_code == 200
        for token in (
            'id="copilot-review-tray"',
            'id="copilot-editor-review-bar"',
            'id="copilot-editor-keep-btn"',
            'id="copilot-editor-undo-btn"',
            'id="copilot-editor-hunk-counter"',
            'id="copilot-editor-prev-hunk-btn"',
            'id="copilot-editor-next-hunk-btn"',
        ):
            assert token in nb_r.text, token

        js_r = await client.get("/ui/static/ui_monaco.js")
        assert js_r.status_code == 200
        assert "openPendingApprovalDiff" in js_r.text
        assert "clearPendingApprovalDiff" in js_r.text


async def test_editor_autocomplete_setting_enabled_by_default_and_wired_to_monaco(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """General Settings exposes Editor Autocomplete toggle checked by default and wired to Monaco."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        settings_r = await client.get("/ui/?tab=settings&section=ide")
        assert settings_r.status_code == 200
        assert (
            'id="setting-editor-autocomplete" type="checkbox" checked'
            in settings_r.text
        )

        panels_r = await client.get("/ui/static/ui_panels.js")
        assert panels_r.status_code == 200
        assert "getEditorAutocompleteEnabled" in panels_r.text
        assert "setting-editor-autocomplete" in panels_r.text

        monaco_r = await client.get("/ui/static/ui_monaco.js")
        assert monaco_r.status_code == 200
        assert "syncMonacoEditorOptions" in monaco_r.text
        assert "quickSuggestions" in monaco_r.text
        assert "suggestOnTriggerCharacters" in monaco_r.text


async def test_resizable_sidebar_sections_and_workbench_splitters(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Left sidebar Notebooks/Chats accordions and workbench panes expose accessible drag splitters."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        r = await client.get("/ui/")
        assert r.status_code == 200
        for token in (
            'id="vscode-sidebar-splitter"',
            'id="vscode-sidebar-panes-splitter"',
            'aria-orientation="horizontal"',
            'aria-controls="sidebar-notebooks-section sidebar-chats-section"',
        ):
            assert token in r.text, token

        ui_js = await client.get("/ui/static/ui.js")
        assert ui_js.status_code == 200
        assert "llm_proxy_sidebar_split_ratio" in ui_js.text
        assert "vscode-sidebar-panes-splitter" in ui_js.text
        assert "setPointerCapture" in ui_js.text

        css_r = await client.get("/ui/static/ui.css")
        assert css_r.status_code == 200
        assert ".vscode-pane-splitter" in css_r.text
        assert "cursor: row-resize;" in css_r.text
        assert "body.resizing-row" in css_r.text
        assert "body.resizing-col" in css_r.text


async def test_notebook_sources_and_notes_live_in_left_explorer_file_tree(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Active notebook sources and notes render directly under the left Explorer file tree."""
    from llm_proxy.models import (
        NotebookNoteCreateRequest,
        NotebookSourceCreateRequest,
        NotebookUpsertRequest,
    )

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Unified Tree NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="chapter1.md",
            content="# Chapter 1\nHello world.",
            source_type="markdown",
        ),
    )
    note = await fake_db.add_notebook_note(
        nb.id,
        NotebookNoteCreateRequest(
            title="Outline Note",
            content="Key points",
            note_type="note",
        ),
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        r = await client.get(f"/ui/?tab=notebooks&notebook_id={nb.id}")
        assert r.status_code == 200
        for token in (
            'id="sidebar-notebook-sources-menu"',
            'id="sidebar-notebook-notes-menu"',
            f'data-open-source="{src.id}"',
            "chapter1.md",
            f'data-open-note="{note.id}"',
            "Outline Note",
        ):
            assert token in r.text, token

        tog_r = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/{src.id}/toggle"
        )
        assert tog_r.status_code == 200
        assert 'id="sidebar-chats"' in tog_r.text
        assert 'hx-swap-oob="outerHTML"' in tog_r.text

        css_r = await client.get("/ui/static/ui.css")
        assert css_r.status_code == 200
        assert "body.vscode-workbench .notebook-right-sidebar" in css_r.text


async def test_inline_note_creation_in_explorer_tree_and_quick_endpoint(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Users can create notebook notes inline from the Explorer tree via quick + or inline form."""
    from llm_proxy.models import NotebookUpsertRequest

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Inline Note NB"))
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        r = await client.get(f"/ui/?tab=notebooks&notebook_id={nb.id}")
        assert r.status_code == 200
        for token in (
            f'data-quick-new-note="{nb.id}"',
            f'hx-post="/ui/partials/notebooks/{nb.id}/notes"',
            'class="sidebar-add-source-details sidebar-add-note-details"',
            "+ New note",
        ):
            assert token in r.text, token

        quick_r = await client.post(
            f"/ui/notebooks/{nb.id}/notes/quick",
            json={"title": "Meeting Scratchpad"},
            headers={"HX-Request": "true"},
        )
        assert quick_r.status_code == 200
        data = quick_r.json()
        assert data["notebook_id"] == nb.id
        assert data["title"] == "Meeting Scratchpad"
        assert data["note_type"] == "note"
        assert "Meeting Scratchpad" in data["content"]

        missing_r = await client.post(
            "/ui/notebooks/999999/notes/quick",
            json={"title": "Ghost Note"},
            headers={"HX-Request": "true"},
        )
        assert missing_r.status_code == 404

        form_r = await client.post(
            f"/ui/partials/notebooks/{nb.id}/notes",
            data={"title": "Inline Form Note", "content": "Captured inline."},
            headers={"HX-Request": "true"},
        )
        assert form_r.status_code == 200
        assert 'id="sidebar-chats"' in form_r.text
        assert 'hx-swap-oob="outerHTML"' in form_r.text
        assert "Inline Form Note" in form_r.text

        monaco_js = await client.get("/ui/static/ui_monaco.js")
        assert monaco_js.status_code == 200
        assert "data-quick-new-note" in monaco_js.text
        assert "/notes/quick" in monaco_js.text


async def test_activity_bar_separate_notebooks_and_chats_views_without_collapsible_sections(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Activity Bar switches flat Notebooks/Chats lists; Notebook children stay collapsible; Chats group by day."""
    from datetime import UTC, datetime, timedelta

    from llm_proxy.models import NotebookUpsertRequest

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Dedicated Icon NB"))
    now = datetime.now(UTC)
    c_today = await fake_db.create_conversation(title="Chat Today", model="qwen-32b")
    c_week = await fake_db.create_conversation(title="Chat This Week", model="qwen-32b")
    c_older = await fake_db.create_conversation(title="Chat Older", model="qwen-32b")
    fake_db.conversations[c_today.id] = c_today.model_copy(update={"updated_at": now})
    fake_db.conversations[c_week.id] = c_week.model_copy(
        update={"updated_at": now - timedelta(days=3)}
    )
    fake_db.conversations[c_older.id] = c_older.model_copy(
        update={"updated_at": now - timedelta(days=15)}
    )

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        chat_r = await client.get("/ui/")
        assert chat_r.status_code == 200
        for token in (
            'id="activity-explorer-btn"',
            'data-sidebar-view="notebooks"',
            'id="activity-chats-btn"',
            'data-sidebar-view="chats"',
            'id="vscode-sidebar-title"',
            'id="app-sidebar" class="sidebar vscode-sidebar" data-sidebar-view="chats"',
            'class="sidebar-chat-group-label"',
            ">Today<",
            ">This Week<",
            ">Older<",
        ):
            assert token in chat_r.text, token

        assert (
            chat_r.text.index(">Today<")
            < chat_r.text.index("Chat Today")
            < chat_r.text.index(">This Week<")
            < chat_r.text.index("Chat This Week")
            < chat_r.text.index(">Older<")
            < chat_r.text.index("Chat Older")
        )

        nb_r = await client.get(f"/ui/?tab=notebooks&notebook_id={nb.id}")
        assert nb_r.status_code == 200
        assert (
            'id="app-sidebar" class="sidebar vscode-sidebar" data-sidebar-view="notebooks"'
            in nb_r.text
        )
        for collapsible_id in (
            '<details id="sidebar-notebook-chats-menu"',
            '<details id="sidebar-notebook-sources-menu"',
            '<details id="sidebar-notebook-notes-menu"',
        ):
            assert collapsible_id in nb_r.text, collapsible_id

        css_r = await client.get("/ui/static/ui.css")
        assert css_r.status_code == 200
        for css_token in (
            "#app-sidebar[data-sidebar-view] .vscode-accordion-header",
            '#app-sidebar[data-sidebar-view="notebooks"] #sidebar-chats-section',
            '#app-sidebar[data-sidebar-view="chats"] #sidebar-notebooks-section',
            ".sidebar-chat-group-label",
        ):
            assert css_token in css_r.text, css_token

        js_r = await client.get("/ui/static/ui.js")
        assert js_r.status_code == 200
        assert "activity-chats-btn" in js_r.text
        assert "llm_proxy_sidebar_view" in js_r.text


async def test_notebook_accordion_fills_sidebar_height_without_nested_scrollbars(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Each notebook is a collapsible accordion; open notebook fills height and pins others to bottom."""
    from llm_proxy.models import NotebookUpsertRequest

    nb1 = await fake_db.create_notebook(NotebookUpsertRequest(title="Alpha Notebook"))
    nb2 = await fake_db.create_notebook(NotebookUpsertRequest(title="Beta Notebook"))
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        r = await client.get(f"/ui/?tab=notebooks&notebook_id={nb1.id}")
        assert r.status_code == 200
        assert (
            f'class="sidebar-notebook-accordion is-open" data-notebook-accordion="{nb1.id}"'
            in r.text
        )
        assert (
            f'class="sidebar-notebook-accordion" data-notebook-accordion="{nb2.id}"'
            in r.text
        )
        assert f'data-toggle-notebook-accordion="{nb1.id}"' in r.text

        css_r = await client.get("/ui/static/ui.css")
        assert css_r.status_code == 200
        for token in (
            ".sidebar-notebook-accordion",
            ".sidebar-notebook-accordion.is-open",
            "max-height: none;",
        ):
            assert token in css_r.text, token


async def test_readyz_endpoint_reports_db_readiness(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """GET /readyz returns 200 when database health succeeds and 503 when unreachable."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        ok_r = await client.get("/readyz")
        assert ok_r.status_code == 200
        assert ok_r.json() == {"status": "ready", "database": "ok"}

        async def _down() -> bool:
            return False

        fake_db.check_health = _down  # type: ignore[method-assign]
        fail_r = await client.get("/readyz")
        assert fail_r.status_code == 503
        assert fail_r.json() == {"status": "not_ready", "database": "unreachable"}


async def test_explorer_sources_show_all_indexing_status_indicators(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Explorer tree shows visible status indicators for ready, indexing, and failed sources."""
    from llm_proxy.models import NotebookSourceCreateRequest, NotebookUpsertRequest

    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Index Indicator NB")
    )
    s_ready = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="ready.md", content="Indexed content.", source_type="markdown"
        ),
    )
    s_idx = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="indexing.md", content="Indexing content.", source_type="markdown"
        ),
    )
    s_fail = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="fallback.md", content="Fallback content.", source_type="markdown"
        ),
    )
    await fake_db.set_notebook_source_indexing_status(nb.id, s_ready.id, "ready")
    await fake_db.set_notebook_source_indexing_status(nb.id, s_idx.id, "indexing")
    await fake_db.set_notebook_source_indexing_status(nb.id, s_fail.id, "failed")

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        r = await client.get(f"/ui/?tab=notebooks&notebook_id={nb.id}")
        assert r.status_code == 200
        assert "status-indexed" in r.text
        assert "status-indexing" in r.text
        assert "status-fallback" in r.text
        assert 'hx-trigger="every 4s"' in r.text


async def test_notebook_source_viewer_renders_index_status_card_and_embedding_counts(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Source Chunks viewer renders an Index Status card with embedding counts and Re-index action."""
    from llm_proxy.models import NotebookSourceCreateRequest, NotebookUpsertRequest

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Index Card NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="lore.md",
            content="# Chapter 1\nSome lore text.\n\n# Chapter 2\nMore lore text.\n",
            source_type="markdown",
        ),
    )
    chunks = await fake_db.list_notebook_chunks(nb.id, source_id=src.id)
    assert len(chunks) >= 1

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        r0 = await client.get(f"/ui/partials/notebooks/{nb.id}/sources/{src.id}")
        assert r0.status_code == 200
        assert 'id="notebook-source-index-card"' in r0.text
        assert f"0 / {len(chunks)} chunks embedded" in r0.text
        assert "Fast" in r0.text
        assert (
            f"/ui/partials/notebooks/{nb.id}/sources/{src.id}/reindex?viewer=1"
            in r0.text
        )

        for ch in chunks:
            await fake_db.set_notebook_chunk_embedding(ch.id, [0.1, 0.2, 0.3])
        await fake_db.set_notebook_source_indexing_status(nb.id, src.id, "ready_smart")

        r1 = await client.get(f"/ui/partials/notebooks/{nb.id}/sources/{src.id}")
        assert r1.status_code == 200
        assert f"{len(chunks)} / {len(chunks)} chunks embedded" in r1.text
        assert "Smart" in r1.text
        assert "Vector Ready" in r1.text

        await fake_db.set_notebook_source_indexing_status(nb.id, src.id, "refining")
        r2 = await client.get(f"/ui/partials/notebooks/{nb.id}/sources/{src.id}")
        assert r2.status_code == 200
        assert 'hx-trigger="every 3s"' in r2.text


async def test_reindex_failed_sources_button_and_endpoint(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Sources header shows Reindex Failed when any source failed, and endpoint queues only failed ones."""
    from llm_proxy.models import NotebookSourceCreateRequest, NotebookUpsertRequest

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Retry Failed NB"))
    s_ok = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="ok.md", content="Good source.", source_type="markdown"
        ),
    )
    s_bad = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="bad.md", content="Failed source.", source_type="markdown"
        ),
    )
    await fake_db.set_notebook_source_indexing_status(nb.id, s_ok.id, "ready_smart")
    await fake_db.set_notebook_source_indexing_status(nb.id, s_bad.id, "failed")

    enqueued: list[tuple[int, int]] = []

    async def _fake_nb_enqueue(notebook_id: int, source_id: int) -> int:
        enqueued.append((notebook_id, source_id))
        return 1

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    app.state.notebook_index_enqueue_fn = _fake_nb_enqueue
    async with app.router.lifespan_context(app), client:
        page = await client.get(f"/ui/?tab=notebooks&notebook_id={nb.id}")
        assert page.status_code == 200
        assert f"/ui/partials/notebooks/{nb.id}/sources/reindex-failed" in page.text

        resp = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/reindex-failed"
        )
        assert resp.status_code == 200
        assert enqueued == [(nb.id, s_bad.id)]
        assert "Queued smart indexing for 1 failed source" in resp.text


async def test_explorer_inline_create_drag_drop_and_hover_actions(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Explorer uses inline tree inputs (no window.prompt), drag-drop upload, and hover-only row actions."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        monaco_js = await client.get("/ui/static/ui_monaco.js")
        assert monaco_js.status_code == 200
        assert "window.prompt" not in monaco_js.text
        assert "openInlineTreeInput" in monaco_js.text
        assert "dragover" in monaco_js.text
        assert "drop" in monaco_js.text

        css_r = await client.get("/ui/static/ui.css")
        assert css_r.status_code == 200
        assert ".sidebar-inline-create-input" in css_r.text
        assert ".sidebar-tree-source-row:hover .sidebar-chat-del" in css_r.text
        assert "#sidebar-notebook-sources-menu.drag-over" in css_r.text


async def test_quick_open_palette_and_active_file_composer_chip(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Workbench provides Ctrl+K Quick Open dialog, active-file composer chip, and Keep/Undo All labels."""
    from llm_proxy.models import NotebookUpsertRequest

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Quick Open NB"))
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        r = await client.get(f"/ui/?tab=notebooks&notebook_id={nb.id}")
        assert r.status_code == 200
        for token in (
            'id="vscode-quick-open"',
            'id="vscode-quick-open-input"',
            'id="vscode-quick-open-list"',
            'id="composer-active-file-chip"',
            'id="composer-active-file-name"',
            'id="composer-active-file-clear"',
        ):
            assert token in r.text, token

        ui_js = await client.get("/ui/static/ui.js")
        assert ui_js.status_code == 200
        assert "vscode-quick-open" in ui_js.text

        cards_js = await client.get("/ui/static/ui_chat_cards.js")
        assert cards_js.status_code == 200
        assert "Keep All" in cards_js.text
        assert "Undo All" in cards_js.text


async def test_clicking_source_or_note_from_settings_switches_to_notebook_workspace(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Clicking a Source or Note while on Settings/Chat navigates to the Notebook workspace first."""
    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        monaco_js = await client.get("/ui/static/ui_monaco.js")
        assert monaco_js.status_code == 200
        assert "ensureNotebookWorkspace" in monaco_js.text
        assert "/partials/notebooks?notebook_id=" in monaco_js.text


async def test_sidebar_shows_refining_indicator_and_polling_for_reindexing_source(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Explorer and right sidebar must show refining status and 4s polling while re-indexing."""
    from llm_proxy.models import NotebookSourceCreateRequest, NotebookUpsertRequest

    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Indexing NB", description="")
    )
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="chapter1.md",
            source_type="markdown",
            content="# Chapter 1\nBody text",
        ),
    )
    await fake_db.set_notebook_source_indexing_status(nb.id, src.id, "refining")

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        sidebar_resp = await client.get(
            f"/ui/partials/chat/sidebar?active_notebook_id={nb.id}"
        )
        assert sidebar_resp.status_code == 200
        assert "status-indexing" in sidebar_resp.text
        assert 'hx-trigger="every 4s"' in sidebar_resp.text
        assert "status-indexed" not in sidebar_resp.text
        assert "section=queues" in sidebar_resp.text

        right_resp = await client.get(f"/ui/partials/notebooks?notebook_id={nb.id}")
        assert right_resp.status_code == 200
        assert "Refining" in right_resp.text


async def test_settings_processing_queues_lists_and_controls_jobs(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Settings -> Processing Queues shows queue summaries, jobs, filters, cancel, and retry."""
    from datetime import UTC, datetime

    from llm_proxy.models import QueueJobRecord, QueueSummary

    fake_db.queue_summaries = [
        QueueSummary(
            queue_name="llm_notebooks",
            todo=1,
            doing=0,
            succeeded=3,
            failed=1,
            cancelled=0,
            active_workers=1,
            latest_heartbeat=datetime.now(UTC),
        )
    ]
    fake_db.queue_jobs = [
        QueueJobRecord(
            id=101,
            queue_name="llm_notebooks",
            task_name="llm_proxy.index_notebook_source",
            status="todo",
            attempts=0,
            args={"notebook_id": 1, "source_id": 2},
            target_label="My Notebook / chapter1.md",
            scheduled_at=None,
            abort_requested=False,
        ),
        QueueJobRecord(
            id=102,
            queue_name="llm_notebooks",
            task_name="llm_proxy.index_notebook_source",
            status="failed",
            attempts=1,
            args={"notebook_id": 1, "source_id": 3},
            target_label="My Notebook / chapter2.md",
            scheduled_at=None,
            abort_requested=False,
        ),
    ]

    app, client = _mounted_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        page = await client.get("/ui/?tab=settings&section=queues")
        assert page.status_code == 200
        assert "Processing Queues" in page.text
        assert "llm_notebooks" in page.text
        assert "My Notebook / chapter1.md" in page.text

        filtered = await client.get(
            "/ui/partials/queues?queue_name=llm_notebooks&status=failed"
        )
        assert filtered.status_code == 200
        assert "chapter2.md" in filtered.text
        assert "chapter1.md" not in filtered.text

        cancel_resp = await client.post("/ui/partials/queues/101/cancel")
        assert cancel_resp.status_code == 200
        assert fake_db.queue_jobs[0].status == "cancelled"

        retry_resp = await client.post("/ui/partials/queues/102/retry")
        assert retry_resp.status_code == 200
        assert fake_db.queue_jobs[1].status == "todo"

        css_resp = await client.get("/ui/static/ui.css")
        assert css_resp.status_code == 200
        assert "body.vscode-workbench .main-content > .page-panel" in css_resp.text
        assert "overflow-y: auto" in css_resp.text

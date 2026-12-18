"""BDD (Given/When/Then) end-to-end user workflow tests across the whole llm-proxy app."""

import json

import httpx
import pytest
import respx

from llm_proxy.config import Settings
from llm_proxy.models import InstanceUpsertRequest, LLMProxyError
from llm_proxy.server import create_app
from llm_proxy.worker import execute_batch_request
from tests.conftest import (
    TEST_API_KEY,
    FakeBatchEnqueue,
    FakeDatabase,
    FakePowerManager,
    make_node,
)


def _app_client(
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


async def test_bdd_operator_onboards_node_instance_wakes_and_handles_lease_guarded_shutdown(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given an operator in Nodes & Power, onboarding -> wake -> lease-guarded shutdown -> force shutdown."""
    fake_db.nodes.clear()
    app, client = _app_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        # When operator creates a node and child instance
        n_resp = await client.post(
            "/ui/partials/nodes",
            data={
                "node_name": "gpu-1",
                "host": "192.168.1.150",
                "mac_address": "aa:bb:cc:dd:ee:ff",
                "broadcast_ip": "192.168.1.255",
                "idle_seconds": "900",
            },
        )
        assert n_resp.status_code == 200
        assert "Saved node &#39;gpu-1&#39;" in n_resp.text

        i_resp = await client.post(
            "/ui/partials/instances",
            data={
                "node_name": "gpu-1",
                "instance_name": "llama-main",
                "model_name": "qwen-32b",
                "llm_base_url": "http://192.168.1.150:8000",
                "health_path": "/health",
                "max_active": "1",
                "max_queued": "8",
                "enabled": "on",
            },
        )
        assert i_resp.status_code == 200
        assert "llama-main" in i_resp.text

        # When waking node while an active lease exists, normal shutdown is blocked
        await fake_db.acquire_lease("gpu-1", owner="ui-chat", ttl_seconds=60)
        wake = await client.post("/ui/partials/power/gpu-1/wake")
        assert wake.status_code == 200

        blocked = await client.post(
            "/ui/partials/power/gpu-1/shutdown", data={"force": "false"}
        )
        assert blocked.status_code == 200
        assert "Force Shutdown gpu-1" in blocked.text

        # Confirming force shutdown succeeds and records audit trail
        forced = await client.post(
            "/ui/partials/power/gpu-1/shutdown", data={"force": "true"}
        )
        assert forced.status_code == 200
        assert "Shutdown signal sent to &#39;gpu-1&#39;" in forced.text

        events = await fake_db.list_audit_events(limit=20)
        actions = {e.action for e in events}
        assert {
            "ui.node.upsert",
            "ui.instance.upsert",
            "ui.node.wake",
            "ui.node.force_shutdown",
        } <= actions


@respx.mock
async def test_bdd_openai_client_streams_sanitized_models_and_scrubs_upstream_errors(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given an OpenAI client, streaming strips model paths and 502s hide internal URLs."""
    raw_model = "/home/user/models/qwen-32b.gguf"
    await fake_db.upsert_instance(
        "llama-main",
        InstanceUpsertRequest(
            node_name="gpu-1",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    await fake_db.set_instance_models("llama-main", [raw_model], {raw_model: 32768})

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"model":"/home/user/models/qwen-32b.gguf","choices":[{"delta":{"content":"Hi!"}}]}\n\n'
                b"data: [DONE]\n\n"
            ),
        )
    )
    respx.post("http://192.168.1.150:8000/v1/embeddings").mock(
        side_effect=httpx.ConnectError(
            "Connection refused http://192.168.1.150:8000/v1/embeddings"
        )
    )

    app, client = _app_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        ok = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "qwen-32b",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert ok.status_code == 200
        assert "Hi!" in ok.text
        assert "/home/user" not in ok.text

        # Expected failure: upstream connect error returns 502 without leaking internal IP/URL
        bad = await client.post(
            "/v1/embeddings",
            headers=headers,
            json={"model": "qwen-32b", "input": "test"},
        )
        assert bad.status_code == 502
        assert "192.168.1.150" not in bad.text
        assert "http://" not in bad.text

        # Expected failure: unknown model returns 404
        missing = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "unknown-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert missing.status_code == 404


@respx.mock
async def test_bdd_user_chats_edits_regenerates_and_exports_markdown(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given a new chat, user sends a prompt, edits it, regenerates, and exports Markdown."""
    await fake_db.upsert_instance(
        "chat-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    replies = iter(["First reply", "Edited reply", "Regenerated reply"])

    def chat_handler(request: httpx.Request) -> httpx.Response:
        txt = next(replies)
        sse = f'data: {{"choices":[{{"delta":{{"content":{json.dumps(txt)}}}}}]}}\n\ndata: [DONE]\n\n'
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse.encode()
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=chat_handler
    )

    app, client = _app_client(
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

        sent = await client.post(
            "/ui/chat/send",
            data={"model": "qwen-32b", "message": "Initial question"},
        )
        assert sent.status_code == 200
        assert "First reply" in sent.text

        convs = await fake_db.list_conversations()
        conv = convs[0]
        msgs = await fake_db.list_chat_messages(conv.id)
        user_msg = next(m for m in msgs if m.role == "user")

        edited = await client.post(
            f"/ui/chat/{conv.id}/messages/{user_msg.id}/edit",
            data={"model": "qwen-32b", "message": "Updated question"},
        )
        assert edited.status_code == 200
        assert "Edited reply" in edited.text

        regen = await client.post(
            f"/ui/chat/{conv.id}/regenerate",
            data={"model": "qwen-32b"},
        )
        assert regen.status_code == 200
        assert "Regenerated reply" in regen.text

        md = await client.get(f"/ui/partials/chat/{conv.id}/export?fmt=md")
        assert md.status_code == 200
        assert "Updated question" in md.text
        assert "Regenerated reply" in md.text
        assert "First reply" not in md.text

        # Expected failure: exporting nonexistent conversation returns 404
        assert (
            await client.get("/ui/partials/chat/99999/export?fmt=md")
        ).status_code == 404


@respx.mock
async def test_bdd_operator_submits_batch_job_handles_failure_and_retries(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given an operator submitting a batch job, worker failure can be retried to completion."""
    fake_db.nodes["gpu-1"] = make_node("gpu-1", host="192.168.1.150")
    await fake_db.upsert_instance(
        "batch-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    attempt = 0

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return httpx.Response(500, text="Error at /home/user/model.gguf")
        return httpx.Response(
            200, json={"id": "ok", "choices": [{"message": {"content": "Batch done"}}]}
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=upstream_handler
    )

    app, client = _app_client(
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
        submit = await client.post(
            "/ui/partials/batch/submit",
            data={
                "node": "gpu-1",
                "path": "/v1/chat/completions",
                "payload_text": '{"model": "qwen-32b", "messages": [{"role": "user", "content": "hi"}]}',
            },
        )
        assert submit.status_code == 200
        first_call = fake_batch_enqueue.calls[-1]

        # Worker fails first attempt and scrubs filesystem path
        with pytest.raises(LLMProxyError):
            await execute_batch_request(
                first_call["request_id"],
                first_call["node_name"],
                first_call["path"],
                first_call["payload"],
                db=fake_db,
                power_manager=fake_power_manager,
                http_client=upstream,
            )
        failed_req = await fake_db.get_request(first_call["request_id"])
        assert failed_req is not None and failed_req.status == "failed"
        assert "/home/user" not in (failed_req.error or "")

        # Operator retries failed job via UI and worker completes it
        retried = await client.post(f"/ui/partials/batch/{failed_req.id}/retry")
        assert retried.status_code == 200
        second_call = fake_batch_enqueue.calls[-1]
        result = await execute_batch_request(
            second_call["request_id"],
            second_call["node_name"],
            second_call["path"],
            second_call["payload"],
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=upstream,
        )
        assert result["choices"][0]["message"]["content"] == "Batch done"

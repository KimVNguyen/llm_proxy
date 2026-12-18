"""Phase 4 unit tests for durable batch routes (/api/batch/jobs) and Procrastinate worker."""

import httpx
import pytest
import respx

from llm_proxy.config import Settings
from llm_proxy.models import LLMProxyError, NodeBootTimeoutError, NodeNotFoundError
from llm_proxy.server import create_app
from llm_proxy.worker import create_procrastinate_app, execute_batch_request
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


async def test_batch_routes_auth_validation_enqueue_and_polling(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """POST /api/batch/jobs enqueues non-streaming jobs and GET /api/batch/jobs/{id} polls status."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        # Auth enforcement
        assert (
            await client.post(
                "/api/batch/jobs",
                json={
                    "path": "/v1/chat/completions",
                    "payload": {"model": "qwen", "messages": []},
                },
            )
        ).status_code == 401
        assert (await client.get("/api/batch/jobs/101")).status_code == 401

        # Enqueue with omitted node & stream=True forced to stream=False
        resp = await client.post(
            "/api/batch/jobs",
            headers=auth_headers,
            json={
                "path": "/v1/chat/completions",
                "payload": {
                    "model": "qwen-32b",
                    "stream": True,
                    "messages": [{"role": "user", "content": "summarize"}],
                },
            },
        )
        assert resp.status_code == 202
        created = resp.json()
        assert created["status"] == "queued"
        assert created["node"] == "gpu-1"
        job_id = created["job_id"]
        request_id = created["request_id"]

        assert len(fake_batch_enqueue.calls) == 1
        assert fake_batch_enqueue.calls[0]["payload"]["stream"] is False

        # Poll queued
        poll_queued = await client.get(
            f"/api/batch/jobs/{job_id}", headers=auth_headers
        )
        assert poll_queued.status_code == 200
        assert poll_queued.json()["status"] == "queued"

        # Poll running
        await fake_db.mark_request_running(request_id)
        poll_running = await client.get(
            f"/api/batch/jobs/{job_id}", headers=auth_headers
        )
        assert poll_running.status_code == 200
        assert poll_running.json()["status"] == "running"

        # Poll completed
        await fake_db.complete_request(
            request_id,
            status="completed",
            response_json={
                "id": "cmpl-batch",
                "choices": [{"message": {"content": "done"}}],
            },
        )
        poll_done = await client.get(f"/api/batch/jobs/{job_id}", headers=auth_headers)
        assert poll_done.status_code == 200
        assert poll_done.json()["status"] == "completed"
        assert poll_done.json()["response_json"]["id"] == "cmpl-batch"

        # Poll failed
        req2 = await fake_db.create_request(
            node_name="gpu-1",
            path="/v1/chat/completions",
            model="qwen",
            stream=False,
            status="failed",
            request_json={},
            job_id=999,
        )
        await fake_db.complete_request(req2.id, status="failed", error="upstream 500")
        poll_failed = await client.get("/api/batch/jobs/999", headers=auth_headers)
        assert poll_failed.status_code == 200
        assert poll_failed.json()["status"] == "failed"
        assert poll_failed.json()["error"] == "upstream 500"

        # Unknown node -> 404; invalid non-/v1/ path -> 422; unknown job -> 404
        assert (
            await client.post(
                "/api/batch/jobs",
                headers=auth_headers,
                json={"node": "missing", "path": "/v1/chat/completions", "payload": {}},
            )
        ).status_code == 404
        assert (
            await client.post(
                "/api/batch/jobs",
                headers=auth_headers,
                json={"path": "/admin/reset", "payload": {}},
            )
        ).status_code == 422
        assert (
            await client.get("/api/batch/jobs/404404", headers=auth_headers)
        ).status_code == 404


def test_create_procrastinate_app_registers_llm_batch_queue() -> None:
    """create_procrastinate_app wires PsycopgConnector and registers llm_batch task."""
    proc_app = create_procrastinate_app(
        "postgresql://llm_proxy:llm_proxy_dev@127.0.0.1:5432/llm_proxy"
    )
    assert proc_app is not None
    assert "PsycopgConnector" in type(proc_app.connector).__name__
    assert any(
        getattr(task, "queue", None) == "llm_batch" for task in proc_app.tasks.values()
    )


@respx.mock
async def test_execute_batch_request_success_holds_worker_lease_and_saves_response(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
) -> None:
    """Worker task marks running, holds DB lease, wakes node, calls upstream, and saves JSON."""
    req = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="queued",
        request_json={
            "model": "qwen-32b",
            "stream": False,
            "messages": [{"role": "user", "content": "hi"}],
        },
        job_id=201,
    )

    seen_active_leases: list[int] = []

    async def upstream_handler(request: httpx.Request) -> httpx.Response:
        seen_active_leases.append(await fake_db.count_active_leases("gpu-1"))
        return httpx.Response(
            200, json={"id": "batch-ok", "choices": [{"message": {"content": "ok"}}]}
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=upstream_handler
    )

    async with httpx.AsyncClient() as http_client:
        result = await execute_batch_request(
            req.id,
            "gpu-1",
            "/v1/chat/completions",
            {
                "model": "qwen-32b",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=http_client,
        )

    assert result["id"] == "batch-ok"
    assert seen_active_leases == [1]
    assert ("acquire", "gpu-1", req.id) in fake_power_manager.lease_events
    assert ("release", "gpu-1", req.id) in fake_power_manager.lease_events
    assert await fake_db.count_active_leases("gpu-1") == 0

    stored = await fake_db.get_request(req.id)
    assert stored is not None
    assert stored.status == "completed"
    assert stored.response_json is not None and stored.response_json["id"] == "batch-ok"


@respx.mock
async def test_execute_batch_request_failure_modes_release_leases(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
) -> None:
    """Worker records timeout/failed statuses and never leaks DB leases on errors."""
    # 1. Boot timeout
    req_boot = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen",
        stream=False,
        status="queued",
        request_json={"model": "qwen"},
        job_id=301,
    )
    fake_power_manager.wake_error = NodeBootTimeoutError("node did not boot")
    async with httpx.AsyncClient() as http_client:
        with pytest.raises(NodeBootTimeoutError):
            await execute_batch_request(
                req_boot.id,
                "gpu-1",
                "/v1/chat/completions",
                {"model": "qwen"},
                db=fake_db,
                power_manager=fake_power_manager,
                http_client=http_client,
            )

    stored_boot = await fake_db.get_request(req_boot.id)
    assert stored_boot is not None and stored_boot.status == "timeout"
    assert await fake_db.count_active_leases("gpu-1") == 0

    # 2. Upstream 500 error
    fake_power_manager.wake_error = None
    req_500 = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen",
        stream=False,
        status="queued",
        request_json={"model": "qwen"},
        job_id=302,
    )
    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(500, json={"error": "oom"})
    )
    async with httpx.AsyncClient() as http_client:
        with pytest.raises((httpx.HTTPError, LLMProxyError)):
            await execute_batch_request(
                req_500.id,
                "gpu-1",
                "/v1/chat/completions",
                {"model": "qwen"},
                db=fake_db,
                power_manager=fake_power_manager,
                http_client=http_client,
            )

    stored_500 = await fake_db.get_request(req_500.id)
    assert stored_500 is not None and stored_500.status == "failed"
    assert await fake_db.count_active_leases("gpu-1") == 0

    # 3. Missing node
    req_missing = await fake_db.create_request(
        node_name="deleted-node",
        path="/v1/chat/completions",
        model="qwen",
        stream=False,
        status="queued",
        request_json={"model": "qwen"},
        job_id=303,
    )
    async with httpx.AsyncClient() as http_client:
        with pytest.raises(NodeNotFoundError):
            await execute_batch_request(
                req_missing.id,
                "deleted-node",
                "/v1/chat/completions",
                {"model": "qwen"},
                db=fake_db,
                power_manager=fake_power_manager,
                http_client=http_client,
            )

    stored_missing = await fake_db.get_request(req_missing.id)
    assert stored_missing is not None and stored_missing.status == "failed"


@respx.mock
async def test_execute_batch_request_routes_to_matching_instance_with_api_key(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
) -> None:
    """Worker routes to matching node instance and forwards decrypted instance Bearer token."""
    from llm_proxy.models import InstanceUpsertRequest

    await fake_db.upsert_instance(
        "batch-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="batch-model",
            llm_base_url="http://192.168.1.150:8010",
            api_key="batch-upstream-secret",
        ),
    )
    req = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="batch-model",
        stream=False,
        status="queued",
        request_json={"model": "batch-model", "stream": False, "messages": []},
        job_id=401,
    )

    captured_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"id": "inst-batch-ok"})

    respx.post("http://192.168.1.150:8010/v1/chat/completions").mock(
        side_effect=handler
    )

    async with httpx.AsyncClient() as http_client:
        result = await execute_batch_request(
            req.id,
            "gpu-1",
            "/v1/chat/completions",
            {"model": "batch-model", "stream": True, "messages": []},
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=http_client,
        )

    assert result["id"] == "inst-batch-ok"
    assert captured_auth == ["Bearer batch-upstream-secret"]


@respx.mock
async def test_execute_batch_request_uses_persisted_instance_and_db_execution_slot(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
) -> None:
    """Worker respects persisted instance_name (EDGE-10) and DB execution slot (EDGE-3)."""
    import asyncio

    from llm_proxy.models import InstanceUpsertRequest

    await fake_db.upsert_instance(
        "inst-1",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="shared",
            llm_base_url="http://192.168.1.150:8011",
            max_active=1,
        ),
    )
    await fake_db.upsert_instance(
        "inst-2",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="shared",
            llm_base_url="http://192.168.1.150:8012",
            max_active=1,
        ),
    )
    req = await fake_db.create_request(
        node_name="gpu-1",
        instance_name="inst-2",
        path="/v1/chat/completions",
        model="shared",
        stream=False,
        status="queued",
        request_json={"model": "shared", "messages": []},
        job_id=501,
    )

    in_flight = 0
    max_seen = 0

    async def handler_2(_request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_seen
        in_flight += 1
        max_seen = max(max_seen, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return httpx.Response(200, json={"id": "from-inst-2"})

    respx.post("http://192.168.1.150:8012/v1/chat/completions").mock(
        side_effect=handler_2
    )

    async with httpx.AsyncClient() as http_client:
        async with fake_db.hold_execution_slot("instance:inst-2", 1):
            task = asyncio.create_task(
                execute_batch_request(
                    req.id,
                    "gpu-1",
                    "/v1/chat/completions",
                    {"model": "shared", "messages": []},
                    db=fake_db,
                    power_manager=fake_power_manager,
                    http_client=http_client,
                )
            )
            await asyncio.sleep(0.03)
            assert in_flight == 0
        res = await task

    assert res["id"] == "from-inst-2"
    assert max_seen == 1


async def test_worker_heartbeat_loop_touches_and_cleans_up_file(tmp_path) -> None:
    """_worker_heartbeat_loop creates/refreshes heartbeat file and removes it on cancellation."""
    import asyncio
    import contextlib

    from llm_proxy.worker import _worker_heartbeat_loop

    hb_path = tmp_path / "worker.heartbeat"
    task = asyncio.create_task(_worker_heartbeat_loop(hb_path, interval_seconds=0.02))
    try:
        for _ in range(25):
            if hb_path.exists():
                break
            await asyncio.sleep(0.01)
        assert hb_path.exists()
        first_mtime = hb_path.stat().st_mtime
        await asyncio.sleep(0.04)
        assert hb_path.stat().st_mtime >= first_mtime
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert not hb_path.exists()


async def test_execute_batch_request_skips_cancelled_job_without_waking_node(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
) -> None:
    """Worker skips a cancelled batch job cleanly without waking the GPU node or overwriting error."""
    req = await fake_db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="queued",
        request_json={
            "model": "qwen-32b",
            "messages": [{"role": "user", "content": "hi"}],
        },
        job_id=601,
    )
    await fake_db.complete_request(req.id, status="failed", error="Cancelled by user")

    async with httpx.AsyncClient() as http_client:
        result = await execute_batch_request(
            req.id,
            "gpu-1",
            "/v1/chat/completions",
            {"model": "qwen-32b", "messages": [{"role": "user", "content": "hi"}]},
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=http_client,
        )

    assert result == {"skipped": True, "status": "failed"}
    assert fake_power_manager.wake_calls == []
    stored = await fake_db.get_request(req.id)
    assert stored is not None
    assert stored.status == "failed"
    assert stored.error == "Cancelled by user"

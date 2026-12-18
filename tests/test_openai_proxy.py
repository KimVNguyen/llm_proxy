"""Phase 3 unit tests for /v1 pass-through, bounded queue, and SSE tee-streaming."""

import asyncio
import json
from contextlib import suppress
from typing import Any

import httpx
import pytest
import respx

from llm_proxy.config import Settings
from llm_proxy.models import NodeBootTimeoutError, QueueFullError
from llm_proxy.routes.openai_proxy import NodeQueue, SSEStreamAccumulator
from llm_proxy.server import create_app
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager


def _build_client(
    *,
    settings: Settings,
    db: FakeDatabase,
    pm: FakePowerManager,
    http_client: httpx.AsyncClient,
    batch_enqueue: FakeBatchEnqueue,
) -> httpx.AsyncClient:
    app = create_app(
        settings=settings,
        db=db,
        power_manager=pm,
        http_client=http_client,
        batch_enqueue_fn=batch_enqueue,
        mount_ui_app=False,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def _wait_event_or_task_error(
    event: asyncio.Event,
    task: asyncio.Task[Any],
    timeout: float = 2.0,
) -> None:
    """Wait for an event unless the producer task finishes/fails first."""
    event_waiter = asyncio.create_task(event.wait())
    done, _ = await asyncio.wait(
        {event_waiter, task},
        timeout=timeout,
        return_when=asyncio.FIRST_COMPLETED,
    )
    if not event_waiter.done():
        event_waiter.cancel()
        with suppress(asyncio.CancelledError):
            await event_waiter
    if event.is_set():
        return
    if task in done:
        task.result()
        raise AssertionError("Background task finished before setting event")
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    raise TimeoutError("Timed out waiting for event")


async def test_proxy_requires_auth_and_returns_503_when_unconfigured(
    test_settings: Settings,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """/v1/* rejects invalid auth with 401 and returns 503 if no nodes exist."""
    empty_db = FakeDatabase(initial_nodes=[])
    pm = FakePowerManager(empty_db)
    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=empty_db,
            pm=pm,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        no_auth = await client.post(
            "/v1/chat/completions", json={"model": "m", "messages": []}
        )
        assert no_auth.status_code == 401

        bad_auth = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer nope"},
            json={"model": "m", "messages": []},
        )
        assert bad_auth.status_code == 401

        unconfigured = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={"model": "m", "messages": []},
        )
        assert unconfigured.status_code == 503


async def test_node_queue_bounds_concurrency_waiting_and_cancellation() -> None:
    """NodeQueue bounds active/waiting counts, raises QueueFullError, and handles cancels."""
    queue = NodeQueue(max_active=1, max_queued=1)
    entered_first = asyncio.Event()
    release_first = asyncio.Event()

    async def worker(
        entered: asyncio.Event | None = None, hold: asyncio.Event | None = None
    ) -> None:
        async with queue.acquire():
            if entered is not None:
                entered.set()
            if hold is not None:
                await hold.wait()

    t1 = asyncio.create_task(worker(entered=entered_first, hold=release_first))
    t2: asyncio.Task[None] | None = None
    try:
        await _wait_event_or_task_error(entered_first, t1)

        # Waiter #1 fills the waiting queue (max_queued=1)
        t2 = asyncio.create_task(worker())
        await asyncio.sleep(0)
        assert queue.waiting == 1

        # Waiter #2 immediately overflows
        with pytest.raises(QueueFullError):
            async with queue.acquire():
                pass

        # Cancelling waiter #1 frees the waiting slot immediately
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2
        assert queue.waiting == 0

        release_first.set()
        await t1
    finally:
        release_first.set()
        for task in (t2, t1):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


async def test_proxy_returns_429_when_node_queue_is_full(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Saturating max_active + max_queued returns 429 with Retry-After and OpenAI error body."""
    # Configure node with max_active=1, max_queued=0 so second concurrent request overflows
    fake_db.nodes["gpu-1"] = fake_db.nodes["gpu-1"].model_copy(
        update={"max_active": 1, "max_queued": 0}
    )

    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        first_started.set()
        await release_first.wait()
        return httpx.Response(200, json={"id": "ok", "choices": []})

    upstream_transport = httpx.MockTransport(slow_handler)
    async with (
        httpx.AsyncClient(transport=upstream_transport) as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        t1 = asyncio.create_task(
            client.post(
                "/v1/chat/completions",
                headers=auth_headers,
                json={"model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
            )
        )
        try:
            await _wait_event_or_task_error(first_started, t1)

            overflow = await client.post(
                "/v1/chat/completions",
                headers=auth_headers,
                json={
                    "model": "qwen",
                    "messages": [{"role": "user", "content": "hi2"}],
                },
            )
            assert overflow.status_code == 429
            assert "Retry-After" in overflow.headers
            assert overflow.json() == {
                "error": {"message": "Queue full", "type": "rate_limit_error"}
            }

            release_first.set()
            r1 = await t1
            assert r1.status_code == 200
        finally:
            release_first.set()
            if not t1.done():
                t1.cancel()
                with suppress(asyncio.CancelledError):
                    await t1


async def test_proxy_cold_boot_timeout_returns_504_and_releases_lease(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Boot timeout returns 504 and leaves zero active leases behind."""
    fake_power_manager.wake_error = NodeBootTimeoutError("boot timed out")

    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        resp = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={"model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 504
        assert await fake_db.count_active_leases("gpu-1") == 0


@respx.mock
async def test_proxy_non_streaming_forwards_verbatim_logs_db_and_handles_get_and_errors(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Non-streaming pass-through forwards query/headers/body, logs DB, and handles errors/GET."""
    captured_requests: list[httpx.Request] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "model": "qwen-32b",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "Hello!"}}
                ],
            },
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions?foo=bar").mock(
        side_effect=chat_handler
    )
    respx.get("http://192.168.1.150:8000/v1/models").mock(
        return_value=httpx.Response(
            200, json={"object": "list", "data": [{"id": "qwen-32b"}]}
        )
    )
    respx.post("http://192.168.1.150:8000/v1/embeddings").mock(
        return_value=httpx.Response(400, json={"error": {"message": "bad input"}})
    )
    respx.post("http://192.168.1.150:8000/v1/completions").mock(
        side_effect=httpx.ReadTimeout("upstream timed out")
    )

    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        # 1. Successful POST with query params & custom header
        ok = await client.post(
            "/v1/chat/completions?foo=bar",
            headers={**auth_headers, "X-Custom-Trace": "trace-123"},
            json={
                "model": "qwen-32b",
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0.2,
            },
        )
        assert ok.status_code == 200
        assert ok.json()["choices"][0]["message"]["content"] == "Hello!"
        forwarded = captured_requests[0]
        assert forwarded.headers.get("x-custom-trace") == "trace-123"
        assert forwarded.headers.get("authorization") != auth_headers["Authorization"]

        # 2. Bodyless GET /v1/models
        models_resp = await client.get("/v1/models", headers=auth_headers)
        assert models_resp.status_code == 200
        assert models_resp.json()["data"][0]["id"] == "qwen-32b"

        # 3. Upstream 4xx propagation
        err_resp = await client.post(
            "/v1/embeddings",
            headers=auth_headers,
            json={"model": "qwen-32b", "input": "bad"},
        )
        assert err_resp.status_code == 400

        # 4. Upstream timeout -> 504 + status='timeout' with generic client detail
        to_resp = await client.post(
            "/v1/completions",
            headers=auth_headers,
            json={"model": "qwen-32b", "prompt": "hi"},
        )
        assert to_resp.status_code == 504
        assert "Upstream request timed out" in to_resp.json()["detail"]
        assert "192.168.1.150" not in to_resp.text
        assert "http://" not in to_resp.text

    reqs = await fake_db.list_requests()
    statuses_by_path = {r.path: r for r in reqs}
    assert statuses_by_path["/v1/chat/completions"].status == "completed"
    assert statuses_by_path["/v1/chat/completions"].model == "qwen-32b"
    assert statuses_by_path["/v1/chat/completions"].response_json is not None
    assert statuses_by_path["/v1/models"].status == "completed"
    assert statuses_by_path["/v1/embeddings"].status == "failed"
    assert statuses_by_path["/v1/completions"].status == "timeout"
    assert await fake_db.count_active_leases("gpu-1") == 0


def test_sse_stream_accumulator_content_tools_usage_split_utf8_and_cap() -> None:
    """SSEStreamAccumulator merges content, tool_calls, usage, split chunks, and enforces 2MB cap."""
    acc = SSEStreamAccumulator(max_bytes=2 * 1024 * 1024)
    chunks = [
        b'data: {"id":"1","choices":[{"index":0,"delta":{"role":"assistant","content":"Hel"}}]}\n\n',
        b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"lo ',
        "🌍".encode()[:2],  # split multi-byte UTF-8 sequence across chunks
    ]
    chunks.append("🌍".encode()[2:] + b'"}}]}\n\n')
    chunks.append(
        b'data: {"id":"1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"lookup","arguments":"{\\"q\\":"}}]}}]}\n\n'
    )
    chunks.append(
        b'data: {"id":"1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"edge-1\\"}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":5,"completion_tokens":7}}\n\n'
    )
    chunks.append(b"data: [DONE]\n\n")

    for chunk in chunks:
        acc.feed(chunk)

    text, summary = acc.finalize()
    assert acc.truncated is False
    assert text == "Hello 🌍"
    assert summary["finish_reason"] == "tool_calls"
    assert summary["usage"] == {"prompt_tokens": 5, "completion_tokens": 7}
    assert summary["tool_calls"][0]["id"] == "call_1"
    assert summary["tool_calls"][0]["function"]["name"] == "lookup"
    assert json.loads(summary["tool_calls"][0]["function"]["arguments"]) == {
        "q": "edge-1"
    }

    # Memory cap enforcement
    capped = SSEStreamAccumulator(max_bytes=120)
    big_piece = "x" * 200
    for i in range(5):
        payload = json.dumps(
            {"choices": [{"index": 0, "delta": {"content": f"{i}:{big_piece}"}}]}
        )
        capped.feed(f"data: {payload}\n\n".encode())
    capped_text, _ = capped.finalize()
    assert capped.truncated is True
    assert len(capped_text.encode("utf-8")) <= 250


def test_sse_stream_accumulator_feed_event_matches_feed() -> None:
    """feed_event() produces the exact same summary and content as feed() without double parsing."""
    events = [
        {
            "id": "1",
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "Hello "}}
            ],
        },
        {
            "id": "1",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "content": "world",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "ping", "arguments": "{}"},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4},
            "timings": {"prompt_n": 3, "predicted_n": 4},
        },
    ]
    acc_bytes = SSEStreamAccumulator()
    acc_events = SSEStreamAccumulator()
    for ev in events:
        acc_bytes.feed(f"data: {json.dumps(ev)}\n\n".encode())
        acc_events.feed_event(ev)
    acc_bytes.feed(b"data: [DONE]\n\n")

    assert acc_events.finalize() == acc_bytes.finalize()


async def test_proxy_streaming_tees_sse_and_handles_midstream_error_and_cap(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Streaming SSE forwards chunks verbatim, saves assembled_text, and handles mid-stream errors."""
    sse_chunks = [
        b'data: {"choices":[{"index":0,"delta":{"content":"First "}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{"content":"Second"}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"total_tokens":12}}\n\n',
        b"data: [DONE]\n\n",
    ]

    class FakeStreamBody(httpx.AsyncByteStream):
        def __init__(self, parts: list[bytes], fail_after: int | None = None) -> None:
            self.parts = parts
            self.fail_after = fail_after

        async def __aiter__(self):
            for idx, part in enumerate(self.parts):
                if self.fail_after is not None and idx >= self.fail_after:
                    raise httpx.ReadError("stream interrupted")
                yield part

    mode = {"fail_after": None, "parts": sse_chunks}

    async def stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=FakeStreamBody(mode["parts"], fail_after=mode["fail_after"]),
        )

    settings = test_settings.model_copy(update={"stream_capture_max_bytes": 100})
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(stream_handler)) as upstream,
        _build_client(
            settings=settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        # 1. Complete stream
        resp = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={
                "model": "qwen",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        assert resp.content == b"".join(sse_chunks)

        # 2. Client still receives full payload even when DB capture buffer is capped
        huge_chunks = [
            f'data: {{"choices":[{{"index":0,"delta":{{"content":"{"A" * 80}"}}}}]}}\n\n'.encode(),
            f'data: {{"choices":[{{"index":0,"delta":{{"content":"{"B" * 80}"}}}}]}}\n\n'.encode(),
            b"data: [DONE]\n\n",
        ]
        mode["parts"] = huge_chunks
        capped_resp = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={
                "model": "qwen",
                "stream": True,
                "messages": [{"role": "user", "content": "big"}],
            },
        )
        assert capped_resp.status_code == 200
        assert capped_resp.content == b"".join(huge_chunks)

        # 3. Mid-stream error writes partial text + failed status and frees lease
        mode["parts"] = sse_chunks
        mode["fail_after"] = 1
        with pytest.raises(httpx.ReadError):
            await client.post(
                "/v1/chat/completions",
                headers=auth_headers,
                json={
                    "model": "qwen",
                    "stream": True,
                    "messages": [{"role": "user", "content": "fail"}],
                },
            )

    reqs = sorted(fake_db.requests.values(), key=lambda r: r.id)
    assert reqs[0].stream is True
    assert reqs[0].status == "completed"
    assert reqs[0].assembled_text == "First Second"
    assert reqs[1].status == "completed"
    assert reqs[2].status == "failed"
    assert reqs[2].assembled_text == "First "
    assert await fake_db.count_active_leases("gpu-1") == 0


@respx.mock
async def test_proxy_routes_by_model_and_instance_header(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Multiple instances on one node route by model name and X-LLM-Instance header."""
    from llm_proxy.models import InstanceUpsertRequest

    await fake_db.upsert_instance(
        "vllm-chat",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    await fake_db.upsert_instance(
        "embed-srv",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="nomic-embed",
            llm_base_url="http://192.168.1.150:8001",
        ),
    )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(200, json={"target": "8000"})
    )
    respx.post("http://192.168.1.150:8001/v1/embeddings").mock(
        return_value=httpx.Response(200, json={"target": "8001"})
    )

    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        r_embed = await client.post(
            "/v1/embeddings",
            headers=auth_headers,
            json={"model": "nomic-embed", "input": "hello"},
        )
        assert r_embed.status_code == 200
        assert r_embed.json() == {"target": "8001"}

        r_chat = await client.post(
            "/v1/chat/completions",
            headers={**auth_headers, "X-LLM-Instance": "vllm-chat"},
            json={"model": "any-alias", "messages": []},
        )
        assert r_chat.status_code == 200
        assert r_chat.json() == {"target": "8000"}

        # Synced models list also routes requests to the matching instance
        await fake_db.set_instance_models("embed-srv", ["bge-large"])
        r_synced = await client.post(
            "/v1/embeddings",
            headers=auth_headers,
            json={"model": "bge-large", "input": "hi"},
        )
        assert r_synced.status_code == 200
        assert r_synced.json() == {"target": "8001"}

    assert await fake_db.count_active_leases("gpu-1") == 0


@respx.mock
async def test_instance_api_key_encrypted_at_rest_and_forwarded_upstream(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Upstream instance API key is encrypted by SecretBox, hidden on InstanceRecord, and sent upstream."""
    from llm_proxy.crypto import SecretBox
    from llm_proxy.models import InstanceUpsertRequest

    box = SecretBox("my-encryption-secret")
    token = box.encrypt("upstream-secret-token")
    assert token and "upstream-secret-token" not in token
    assert box.decrypt(token) == "upstream-secret-token"

    saved = await fake_db.upsert_instance(
        "strata-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="strata-model",
            llm_base_url="http://192.168.1.150:8002",
            api_key="upstream-secret-token",
        ),
    )
    assert saved.has_api_key is True
    assert "upstream-secret-token" not in saved.model_dump_json()

    captured_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"ok": True})

    respx.post("http://192.168.1.150:8002/v1/chat/completions").mock(
        side_effect=handler
    )

    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        resp = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={"model": "strata-model", "messages": []},
        )
        assert resp.status_code == 200

    assert captured_auth == ["Bearer upstream-secret-token"]


@respx.mock
async def test_proxy_strips_filesystem_model_paths_and_maps_upstream_id(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """/v1/models and /v1/chat/completions never leak local filesystem paths in responses or logs."""
    from llm_proxy.models import InstanceUpsertRequest

    raw_path = (
        "/home/user/.cache/huggingface/hub/gemma/snapshots/123/gemma-4-E4B.Q4_K_M.gguf"
    )
    await fake_db.upsert_instance(
        "llama",
        InstanceUpsertRequest(
            node_name="gpu-1",
            llm_base_url="http://192.168.1.155:8080",
        ),
    )
    await fake_db.set_instance_models("llama", [raw_path], {raw_path: 131072})

    respx.get("http://192.168.1.155:8080/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {
                        "id": raw_path,
                        "root": raw_path,
                        "meta": {"path": raw_path, "n_ctx_train": 131072},
                    }
                ],
                "models": [{"name": raw_path, "model": raw_path}],
            },
        )
    )

    seen_bodies: list[dict[str, object]] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if body.get("stream"):
            sse = (
                f'data: {{"model": "{raw_path}", "choices": [{{"delta": {{"content": "Hi"}}}}]}}\n\n'
                "data: [DONE]\n\n"
            ).encode()
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        return httpx.Response(
            200,
            json={"model": raw_path, "choices": [{"message": {"content": "Hello"}}]},
        )

    respx.post("http://192.168.1.155:8080/v1/chat/completions").mock(
        side_effect=chat_handler
    )

    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        models_resp = await client.get(
            "/v1/models",
            headers={**auth_headers, "X-LLM-Instance": "llama"},
        )
        assert models_resp.status_code == 200
        assert "/home/user" not in models_resp.text
        models_data = models_resp.json()
        assert models_data["data"][0]["id"] == "gemma-4-E4B.Q4_K_M"
        assert "path" not in models_data["data"][0]["meta"]
        assert models_data["models"][0]["name"] == "gemma-4-E4B.Q4_K_M"

        non_stream = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={
                "model": "gemma-4-E4B.Q4_K_M",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert non_stream.status_code == 200
        assert non_stream.json()["model"] == "gemma-4-E4B.Q4_K_M"
        assert "/home/user" not in non_stream.text

        streamed = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={
                "model": "gemma-4-E4B.Q4_K_M",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert streamed.status_code == 200
        assert "gemma-4-E4B.Q4_K_M" in streamed.text
        assert "/home/user" not in streamed.text

    assert seen_bodies[0]["model"] == raw_path
    assert seen_bodies[1]["model"] == raw_path
    for req in await fake_db.list_requests():
        assert "/home/user" not in req.model
        assert "/home/user" not in str(req.request_json)
        if req.response_json:
            assert "/home/user" not in str(req.response_json)


@respx.mock
async def test_proxy_strips_sensitive_headers_blocks_traversal_and_handles_decrypt_error(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Proxy strips SSO/Cookie/hop headers, rejects traversal paths, and fails closed on decrypt error."""
    from cryptography.fernet import Fernet

    from llm_proxy.crypto import (
        SecretBox,
        _derive_legacy_fernet_key,
        create_secret_box,
        derive_fernet_key,
    )
    from llm_proxy.models import InstanceUpsertRequest, SecretDecryptionError

    assert derive_fernet_key("s") != _derive_legacy_fernet_key("s")
    legacy_token = (
        Fernet(_derive_legacy_fernet_key("old-api-secret"))
        .encrypt(b"upstream-key")
        .decode("ascii")
    )
    rot_settings = test_settings.model_copy(
        update={
            "llm_proxy_encryption_key": "new-enc-secret",
            "llm_proxy_api_key": "old-api-secret",
        }
    )
    rot_box = create_secret_box(rot_settings)
    assert rot_box.decrypt(legacy_token) == "upstream-key"
    rotated_token = rot_box.rotate(legacy_token)
    assert rotated_token != legacy_token
    assert SecretBox("new-enc-secret").decrypt(rotated_token) == "upstream-key"
    with pytest.raises(SecretDecryptionError):
        SecretBox("wrong-secret").decrypt(rotated_token)

    await fake_db.upsert_instance(
        "sec-inst",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="sec-model",
            llm_base_url="http://192.168.1.150:8009",
            api_key="upstream-secret-key",
        ),
    )

    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, json={"id": "ok", "choices": []})

    respx.post("http://192.168.1.150:8009/v1/chat/completions").mock(
        side_effect=handler
    )

    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        for bad_proxy_path in (
            "/v1/..%2fadmin",
            "/v1/chat/%2e%2e/secret",
            "/v1/%252e%252e/x",
        ):
            bad_resp = await client.get(bad_proxy_path, headers=auth_headers)
            assert bad_resp.status_code == 400

        bad_batch = await client.post(
            "/api/batch/jobs",
            headers=auth_headers,
            json={"path": "/v1/%2e%2e/secret", "payload": {"model": "sec-model"}},
        )
        assert bad_batch.status_code == 422

        ok_resp = await client.post(
            "/v1/chat/completions",
            headers={
                **auth_headers,
                "Accept": "application/json",
                "Cookie": "_oauth2_proxy=secret",
                "X-Auth-Request-User": "alice",
                "X-Auth-Request-Email": "alice@example.com",
                "X-Forwarded-For": "10.0.0.1",
                "X-LLM-Node": "gpu-1",
                "X-LLM-Instance": "sec-inst",
                "Connection": "X-Hop-Secret",
                "X-Hop-Secret": "leak",
            },
            json={
                "model": "sec-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert ok_resp.status_code == 200
        assert len(seen_headers) == 1
        fwd = seen_headers[0]
        assert fwd.get("authorization") == "Bearer upstream-secret-key"
        assert fwd.get("accept") == "application/json"
        for stripped in (
            "cookie",
            "x-auth-request-user",
            "x-auth-request-email",
            "x-forwarded-for",
            "x-llm-node",
            "x-llm-instance",
            "x-hop-secret",
        ):
            assert stripped not in fwd

        async def _boom(_instance_name: str) -> str:
            raise SecretDecryptionError("corrupt key")

        fake_db.get_instance_api_key = _boom  # type: ignore[method-assign]
        decrypt_fail = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={
                "model": "sec-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert decrypt_fail.status_code == 500


async def test_v1_models_aggregates_enabled_instances_without_waking(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """GET /v1/models aggregates enabled instance catalogs from DB without waking nodes."""
    from llm_proxy.models import InstanceUpsertRequest, NodeUpsertRequest

    await fake_db.upsert_node(
        "gpu-2",
        NodeUpsertRequest(host="192.168.1.151", llm_base_url=""),
        "aa:bb:cc:dd:ee:02",
    )
    await fake_db.upsert_instance(
        "inst-a",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="model-a",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    await fake_db.set_instance_models("inst-a", ["model-a", "shared-model"])
    await fake_db.upsert_instance(
        "inst-b",
        InstanceUpsertRequest(
            node_name="gpu-2",
            model_name="model-b",
            llm_base_url="http://192.168.1.151:8001",
        ),
    )
    await fake_db.set_instance_models("inst-b", ["model-b", "shared-model"])
    await fake_db.upsert_instance(
        "inst-off",
        InstanceUpsertRequest(
            node_name="gpu-2",
            model_name="disabled-model",
            llm_base_url="http://192.168.1.151:8002",
            enabled=False,
        ),
    )

    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        resp = await client.get("/v1/models", headers=auth_headers)
        assert resp.status_code == 200
        ids = [item["id"] for item in resp.json()["data"]]
        assert ids == ["model-a", "shared-model", "model-b"]
        assert fake_power_manager.wake_calls == []
        assert await fake_db.list_requests() == []


async def test_connect_time_ssrf_policy_blocks_rebound_and_public_ips(
    test_settings: Settings,
) -> None:
    """Guarded DNS resolution rejects loopback, link-local, mapped IPv6, and external IPs."""
    from llm_proxy.net import (
        UpstreamAddressBlockedError,
        UpstreamAddressPolicy,
        resolve_and_check,
    )

    policy = UpstreamAddressPolicy.from_settings(test_settings)

    async def _fake_resolve(host: str, _port: int) -> list[str]:
        return {
            "rebind-loop.example": ["127.0.0.1"],
            "rebind-meta.example": ["169.254.169.254"],
            "rebind-v6.example": ["::ffff:127.0.0.1"],
            "public.example": ["8.8.8.8"],
            "lan.example": ["192.168.1.155"],
            "tailnet.example": ["100.78.196.1"],
        }[host]

    for blocked in (
        "rebind-loop.example",
        "rebind-meta.example",
        "rebind-v6.example",
        "public.example",
    ):
        with pytest.raises(UpstreamAddressBlockedError):
            await resolve_and_check(policy, blocked, 8080, resolver=_fake_resolve)

    assert await resolve_and_check(
        policy, "lan.example", 8080, resolver=_fake_resolve
    ) == ["192.168.1.155"]
    assert await resolve_and_check(
        policy, "tailnet.example", 8080, resolver=_fake_resolve
    ) == ["100.78.196.1"]


async def test_unknown_model_and_disabled_instance_return_404_and_repo_ids_preserved(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """EDGE-13 & EDGE-21: unknown models & disabled instances return 404; repo IDs & collisions safe."""
    from llm_proxy.models import (
        InstanceUpsertRequest,
        normalize_instance_model_catalog,
        sanitize_model_name,
    )

    assert sanitize_model_name("hf.co/Org/Model-Repo") == "hf.co/Org/Model-Repo"
    clean_list, _ctx, up_map = normalize_instance_model_catalog(
        ["/models/a/same.gguf", "/models/b/same.gguf"]
    )
    assert len(clean_list) == 2
    assert len(set(up_map.values())) == 2

    await fake_db.upsert_instance(
        "inst-enabled",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="real-model",
            llm_base_url="http://192.168.1.150:8000",
            enabled=True,
        ),
    )
    await fake_db.upsert_instance(
        "inst-disabled",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="hidden-model",
            llm_base_url="http://192.168.1.150:8001",
            enabled=False,
        ),
    )

    async with (
        httpx.AsyncClient() as upstream,
        _build_client(
            settings=test_settings,
            db=fake_db,
            pm=fake_power_manager,
            http_client=upstream,
            batch_enqueue=fake_batch_enqueue,
        ) as client,
    ):
        unknown = await client.post(
            "/v1/chat/completions",
            headers=auth_headers,
            json={
                "model": "does-not-exist",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert unknown.status_code == 404

        disabled = await client.post(
            "/v1/chat/completions",
            headers={**auth_headers, "X-LLM-Instance": "inst-disabled"},
            json={
                "model": "hidden-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert disabled.status_code == 404

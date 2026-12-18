"""Phases 1 & 2 unit tests for Bearer auth, node CRUD, manual wake, and status routes."""

from datetime import timedelta

import httpx

from llm_proxy.config import Settings
from llm_proxy.models import MacDiscoveryError, NodeBootTimeoutError
from llm_proxy.server import create_app
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager, utcnow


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


async def test_healthz_is_public_and_api_requires_bearer_auth(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """/healthz requires no auth while /api/nodes enforces Bearer token authentication."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        health = await client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        assert (await client.get("/api/nodes")).status_code == 401
        assert (
            await client.get("/api/nodes", headers={"Authorization": "Basic abc"})
        ).status_code == 401
        assert (
            await client.get(
                "/api/nodes", headers={"Authorization": "Bearer wrong-token"}
            )
        ).status_code == 401

        ok = await client.get("/api/nodes", headers=auth_headers)
        assert ok.status_code == 200


async def test_put_node_explicit_mac_override_and_arp_discovery(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """PUT /api/nodes/{name} supports explicit MAC override and ARP auto-discovery."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        explicit = await client.put(
            "/api/nodes/GPU-Main",
            headers=auth_headers,
            json={
                "host": "192.168.1.160",
                "mac_address": "11-22-33-44-55-66",
                "llm_base_url": "http://192.168.1.160:8000",
            },
        )
        assert explicit.status_code in (200, 201)
        data = explicit.json()
        assert data["node_name"] == "gpu-main"
        assert data["mac_address"] == "11:22:33:44:55:66"
        assert (
            "192.168.1.160",
            "11-22-33-44-55-66",
        ) in fake_power_manager.resolve_calls

        fake_power_manager.resolved_mac = "aa:11:bb:22:cc:33"
        auto = await client.put(
            "/api/nodes/gpu-auto",
            headers=auth_headers,
            json={
                "host": "192.168.1.161",
                "llm_base_url": "http://192.168.1.161:8000",
            },
        )
        assert auto.status_code in (200, 201)
        assert auto.json()["mac_address"] == "aa:11:bb:22:cc:33"
        assert ("192.168.1.161", None) in fake_power_manager.resolve_calls


async def test_put_node_validation_and_arp_failure(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """PUT /api/nodes/{name} returns 400 when ARP fails and 400/422 on invalid fields."""
    fake_power_manager.mac_error = MacDiscoveryError("not in /proc/net/arp")

    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        arp_fail = await client.put(
            "/api/nodes/gpu-missing-mac",
            headers=auth_headers,
            json={
                "host": "192.168.1.199",
                "llm_base_url": "http://192.168.1.199:8000",
            },
        )
        assert arp_fail.status_code == 400

        bad_mac = await client.put(
            "/api/nodes/gpu-bad",
            headers=auth_headers,
            json={
                "host": "192.168.1.199",
                "mac_address": "not-a-mac",
                "llm_base_url": "http://192.168.1.199:8000",
            },
        )
        assert bad_mac.status_code in (400, 422)

        bad_concurrency = await client.put(
            "/api/nodes/gpu-bad",
            headers=auth_headers,
            json={
                "host": "192.168.1.199",
                "mac_address": "aa:bb:cc:dd:ee:ff",
                "llm_base_url": "not-a-url",
                "max_active": 0,
            },
        )
        assert bad_concurrency.status_code in (400, 422)


async def test_get_and_delete_nodes(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """GET and DELETE /api/nodes/{name} handle existing and missing nodes."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        listed = await client.get("/api/nodes", headers=auth_headers)
        assert listed.status_code == 200
        assert len(listed.json()) == 1
        assert listed.json()[0]["node_name"] == "gpu-1"

        single = await client.get("/api/nodes/gpu-1", headers=auth_headers)
        assert single.status_code == 200
        assert single.json()["host"] == "192.168.1.150"

        missing = await client.get("/api/nodes/nope", headers=auth_headers)
        assert missing.status_code == 404

        deleted = await client.delete("/api/nodes/gpu-1", headers=auth_headers)
        assert deleted.status_code in (200, 204)

        delete_missing = await client.delete("/api/nodes/gpu-1", headers=auth_headers)
        assert delete_missing.status_code == 404


async def test_manual_wake_and_node_status_routes(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """POST /wake and GET /status expose node power, health, and lease state."""
    fake_db.nodes["gpu-1"] = fake_db.nodes["gpu-1"].model_copy(
        update={
            "last_activity_at": utcnow() - timedelta(seconds=100),
            "idle_seconds": 900,
        }
    )
    fake_power_manager.online = False
    fake_power_manager.healthy = False

    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        woke = await client.post("/api/nodes/gpu-1/wake", headers=auth_headers)
        assert woke.status_code == 200
        assert "gpu-1" in fake_power_manager.wake_calls

        status = await client.get("/api/nodes/gpu-1/status", headers=auth_headers)
        assert status.status_code == 200
        body = status.json()
        assert body["node_name"] == "gpu-1"
        assert body["online"] is True
        assert body["llm_healthy"] is True
        assert body["active_leases"] == 0
        assert body["seconds_until_idle_shutdown"] is not None

        await fake_db.acquire_lease("gpu-1", owner="proxy", ttl_seconds=60)
        busy_status = await client.get("/api/nodes/gpu-1/status", headers=auth_headers)
        assert busy_status.status_code == 200
        assert busy_status.json()["active_leases"] == 1
        assert busy_status.json()["seconds_until_idle_shutdown"] is None

        assert (
            await client.post("/api/nodes/missing/wake", headers=auth_headers)
        ).status_code == 404
        assert (
            await client.get("/api/nodes/missing/status", headers=auth_headers)
        ).status_code == 404

        fake_power_manager.wake_error = NodeBootTimeoutError("timed out")
        timeout_resp = await client.post("/api/nodes/gpu-1/wake", headers=auth_headers)
        assert timeout_resp.status_code == 504


async def test_node_status_checks_child_instances_when_node_url_blank(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """GET /status probes enabled child instances when legacy node llm_base_url is blank."""
    from llm_proxy.models import InstanceUpsertRequest, NodeUpsertRequest

    await fake_db.upsert_node(
        "gpu-node-1",
        NodeUpsertRequest(host="192.168.1.155", llm_base_url=""),
        "aa:bb:cc:dd:ee:09",
    )
    await fake_db.upsert_instance(
        "vllm-off",
        InstanceUpsertRequest(
            node_name="gpu-node-1",
            llm_base_url="http://192.168.1.155:8000",
            enabled=False,
        ),
    )

    async def _only_llm_url_unhealthy(_node) -> bool:
        return False

    fake_power_manager.check_llm_health = _only_llm_url_unhealthy  # type: ignore[method-assign]

    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        no_enabled = await client.get(
            "/api/nodes/gpu-node-1/status", headers=auth_headers
        )
        assert no_enabled.status_code == 200
        assert no_enabled.json()["llm_healthy"] is False

        await fake_db.upsert_instance(
            "llama-up",
            InstanceUpsertRequest(
                node_name="gpu-node-1",
                llm_base_url="http://192.168.1.155:8080",
                enabled=True,
            ),
        )
        with_enabled = await client.get(
            "/api/nodes/gpu-node-1/status", headers=auth_headers
        )
        assert with_enabled.status_code == 200
        assert with_enabled.json()["llm_healthy"] is True


async def test_node_and_instance_validation_rejects_ssrf_and_flag_injection(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Node/instance endpoints reject flag hosts, invalid broadcast IPs, traversal, and SSRF."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        for bad_host in ("-c 1", "user@192.168.1.150"):
            resp = await client.put(
                "/api/nodes/bad-node",
                headers=auth_headers,
                json={"host": bad_host, "mac_address": "aa:bb:cc:dd:ee:01"},
            )
            assert resp.status_code == 422

        bad_bcast = await client.put(
            "/api/nodes/bad-bcast",
            headers=auth_headers,
            json={
                "host": "192.168.1.150",
                "mac_address": "aa:bb:cc:dd:ee:01",
                "broadcast_ip": "not-an-ip",
            },
        )
        assert bad_bcast.status_code == 422

        for bad_health in ("/../../etc/passwd", "//evil.example/health", "/@evil"):
            resp = await client.put(
                "/api/nodes/bad-health",
                headers=auth_headers,
                json={
                    "host": "192.168.1.150",
                    "mac_address": "aa:bb:cc:dd:ee:01",
                    "health_path": bad_health,
                },
            )
            assert resp.status_code == 422

        for ssrf_url in (
            "http://127.0.0.1:8000",
            "http://localhost:8000",
            "http://169.254.169.254",
        ):
            node_resp = await client.put(
                "/api/nodes/bad-ssrf",
                headers=auth_headers,
                json={
                    "host": "192.168.1.150",
                    "mac_address": "aa:bb:cc:dd:ee:01",
                    "llm_base_url": ssrf_url,
                },
            )
            assert node_resp.status_code == 422

            inst_resp = await client.put(
                "/api/instances/bad-inst",
                headers=auth_headers,
                json={
                    "node_name": "gpu-1",
                    "llm_base_url": ssrf_url,
                },
            )
            assert inst_resp.status_code == 422

    loopback_settings = test_settings.model_copy(
        update={"allow_loopback_upstreams": True}
    )
    async with _client(
        settings=loopback_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        allowed_loopback = await client.put(
            "/api/instances/local-vllm",
            headers=auth_headers,
            json={
                "node_name": "gpu-1",
                "llm_base_url": "http://127.0.0.1:8080",
            },
        )
        assert allowed_loopback.status_code == 200


async def test_instances_api_full_crud_and_error_paths(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Instances REST API covers create, list/filter, get, update, secret preservation/clear, sync, delete, and 404s."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        created = await client.put(
            "/api/instances/vllm-main",
            headers=auth_headers,
            json={
                "node_name": "gpu-1",
                "model_name": "qwen-32b",
                "llm_base_url": "http://192.168.1.150:8000",
                "api_key": "inst-secret-1",
            },
        )
        assert created.status_code == 200
        assert created.json()["has_api_key"] is True
        assert await fake_db.get_instance_api_key("vllm-main") == "inst-secret-1"

        orphan = await client.put(
            "/api/instances/orphan",
            headers=auth_headers,
            json={
                "node_name": "no-such-node",
                "llm_base_url": "http://192.168.1.150:8000",
            },
        )
        assert orphan.status_code == 404

        listed_all = await client.get("/api/instances", headers=auth_headers)
        assert listed_all.status_code == 200
        assert any(i["instance_name"] == "vllm-main" for i in listed_all.json())

        listed_filtered = await client.get(
            "/api/instances?node_name=gpu-1", headers=auth_headers
        )
        assert listed_filtered.status_code == 200
        assert [i["instance_name"] for i in listed_filtered.json()] == ["vllm-main"]

        fetched = await client.get("/api/instances/vllm-main", headers=auth_headers)
        assert fetched.status_code == 200
        assert fetched.json()["model_name"] == "qwen-32b"
        assert (
            await client.get("/api/instances/missing", headers=auth_headers)
        ).status_code == 404

        updated = await client.put(
            "/api/instances/vllm-main",
            headers=auth_headers,
            json={
                "node_name": "gpu-1",
                "model_name": "qwen-32b",
                "llm_base_url": "http://192.168.1.150:8001",
                "enabled": False,
            },
        )
        assert updated.status_code == 200
        assert updated.json()["llm_base_url"] == "http://192.168.1.150:8001"
        assert updated.json()["enabled"] is False
        assert updated.json()["has_api_key"] is True
        assert await fake_db.get_instance_api_key("vllm-main") == "inst-secret-1"

        cleared = await client.put(
            "/api/instances/vllm-main",
            headers=auth_headers,
            json={
                "node_name": "gpu-1",
                "model_name": "qwen-32b",
                "llm_base_url": "http://192.168.1.150:8001",
                "api_key": "",
            },
        )
        assert cleared.status_code == 200
        assert cleared.json()["has_api_key"] is False
        assert await fake_db.get_instance_api_key("vllm-main") == ""

        synced = await client.post(
            "/api/instances/vllm-main/sync", headers=auth_headers
        )
        assert synced.status_code == 200
        assert "synced" in synced.json()
        assert (
            await client.post("/api/instances/missing/sync", headers=auth_headers)
        ).status_code == 404

        deleted = await client.delete("/api/instances/vllm-main", headers=auth_headers)
        assert deleted.status_code == 204
        assert (
            await client.get("/api/instances/vllm-main", headers=auth_headers)
        ).status_code == 404
        assert (
            await client.delete("/api/instances/vllm-main", headers=auth_headers)
        ).status_code == 404

        events = await fake_db.list_audit_events(limit=20)
        actions = {e.action for e in events}
        assert {"instance.upsert", "instance.delete"}.issubset(actions)

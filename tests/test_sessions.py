"""Phase 3 unit tests for active session leases (/api/sessions)."""

from datetime import timedelta
from uuid import uuid4

import httpx

from llm_proxy.config import Settings
from llm_proxy.models import NodeBootTimeoutError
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


async def test_sessions_lifecycle_wake_heartbeat_list_and_release(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """POST/GET/heartbeat/DELETE /api/sessions manages whole-session DB leases."""
    clock = {"now": utcnow()}
    fake_db.now_fn = lambda: clock["now"]
    fake_power_manager.online = False
    fake_power_manager.healthy = False

    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        # Auth enforcement
        assert (
            await client.post("/api/sessions", json={"owner": "harnass"})
        ).status_code == 401
        assert (await client.get("/api/sessions")).status_code == 401

        # Create session -> wakes node & acquires lease
        created = await client.post(
            "/api/sessions",
            headers=auth_headers,
            json={"owner": "harnass", "ttl_seconds": 300},
        )
        assert created.status_code == 201
        body = created.json()
        session_id = body["session_id"]
        assert body["node_name"] == "gpu-1"
        assert body["owner"] == "session:harnass"
        assert "gpu-1" in fake_power_manager.wake_calls
        assert await fake_db.count_active_leases("gpu-1") == 1

        # List sessions
        listed = await client.get("/api/sessions", headers=auth_headers)
        assert listed.status_code == 200
        assert len(listed.json()) == 1
        assert listed.json()[0]["session_id"] == session_id

        # Advance clock and heartbeat -> extends expiration
        clock["now"] = clock["now"] + timedelta(seconds=120)
        hb = await client.post(
            f"/api/sessions/{session_id}/heartbeat",
            headers=auth_headers,
            json={"ttl_seconds": 600},
        )
        assert hb.status_code == 200
        assert hb.json()["expires_at"] != body["expires_at"]

        # Delete session -> releases lease cleanly
        deleted = await client.delete(
            f"/api/sessions/{session_id}", headers=auth_headers
        )
        assert deleted.status_code == 204
        assert await fake_db.count_active_leases("gpu-1") == 0

        # Unknown / already deleted session -> 404
        missing_id = uuid4()
        assert (
            await client.post(
                f"/api/sessions/{missing_id}/heartbeat", headers=auth_headers
            )
        ).status_code == 404
        assert (
            await client.delete(f"/api/sessions/{session_id}", headers=auth_headers)
        ).status_code == 404


async def test_sessions_error_cases_unconfigured_missing_and_boot_timeout(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """POST /api/sessions returns 503 when empty, 404 for unknown node, and 504 on timeout."""
    empty_db = FakeDatabase(initial_nodes=[])
    empty_pm = FakePowerManager(empty_db)
    async with _client(
        settings=test_settings,
        db=empty_db,
        pm=empty_pm,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        assert (
            await client.post(
                "/api/sessions", headers=auth_headers, json={"owner": "harnass"}
            )
        ).status_code == 503

    fake_power_manager.wake_error = NodeBootTimeoutError("boot timed out")
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        assert (
            await client.post(
                "/api/sessions",
                headers=auth_headers,
                json={"owner": "harnass", "node": "missing"},
            )
        ).status_code == 404
        assert (
            await client.post(
                "/api/sessions",
                headers=auth_headers,
                json={"owner": "harnass"},
            )
        ).status_code == 504

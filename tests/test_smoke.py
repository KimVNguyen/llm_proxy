"""Smoke tests for isolated ASGI app startup, healthz, and primary UI/API routes."""

import httpx
import pytest

from llm_proxy.config import Settings
from llm_proxy.models import InstanceUpsertRequest
from llm_proxy.server import create_app
from tests.conftest import (
    FakeBatchEnqueue,
    FakeDatabase,
    FakePowerManager,
)


@pytest.mark.smoke
async def test_smoke_app_startup_health_and_primary_routes(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """App starts cleanly and serves /healthz, /ui/* tabs/assets, and /api/* + /v1/* routes."""
    await fake_db.upsert_instance(
        "smoke-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    strict_settings = test_settings.model_copy(update={"ui_require_auth": True})
    app = create_app(
        settings=strict_settings,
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
        health = await client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        # Expected failure: unauthenticated UI/API requests rejected when auth is enabled
        assert (await client.get("/ui/")).status_code == 401
        assert (await client.get("/api/nodes")).status_code == 401

        for path in (
            "/ui/",
            "/ui/?tab=nodes",
            "/ui/?tab=requests",
            "/ui/?tab=batch",
            "/ui/static/ui.js",
            "/ui/static/ui_markdown.js",
            "/ui/static/ui_panels.js",
            "/ui/static/ui_chat_cards.js",
            "/ui/static/ui.css",
            "/ui/static/htmx.min.js",
            "/api/nodes",
            "/api/instances",
            "/api/sessions",
            "/v1/models",
        ):
            resp = await client.get(path, headers=auth_headers)
            assert resp.status_code == 200, (
                f"Expected 200 for {path}, got {resp.status_code}"
            )

        # Expected failure: unknown route returns 404
        assert (
            await client.get("/nonexistent-smoke-route", headers=auth_headers)
        ).status_code == 404

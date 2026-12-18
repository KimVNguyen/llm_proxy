"""Unit tests for automatic SHA-256 static asset cache-busting (Story S0.1)."""

import hashlib
import re
from pathlib import Path

import httpx

from llm_proxy.config import Settings
from llm_proxy.server import create_app
from llm_proxy.ui import STATIC_DIR, build_static_asset_hashes, make_static_url_helper
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager


def test_build_static_asset_hashes_matches_sha256_prefix(tmp_path: Path) -> None:
    """Each top-level static file maps to the first 8 hex chars of its SHA-256."""
    sample = tmp_path / "app.js"
    sample.write_bytes(b"console.log('hello');\n")
    expected = hashlib.sha256(b"console.log('hello');\n").hexdigest()[:8]

    hashes = build_static_asset_hashes(tmp_path)
    assert hashes["app.js"] == expected

    helper = make_static_url_helper("/ui", hashes)
    assert helper("app.js") == f"/ui/static/app.js?v={expected}"
    assert helper("/app.js") == f"/ui/static/app.js?v={expected}"
    assert helper("missing.js") == "/ui/static/missing.js"


async def test_rendered_ui_uses_sha256_cache_busting_for_static_assets(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """GET /ui/ renders ?v=<8-hex> hashes matching actual static files on disk."""
    app = create_app(
        settings=Settings(ui_require_auth=False),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/ui/")

    assert resp.status_code == 200
    body = resp.text
    for filename in (
        "ui.css",
        "htmx.min.js",
        "ui_markdown.js",
        "ui_panels.js",
        "ui_chat_cards.js",
        "ui_monaco.js",
        "ui_sse.js",
        "ui.js",
    ):
        expected = hashlib.sha256((STATIC_DIR / filename).read_bytes()).hexdigest()[:8]
        assert f"/ui/static/{filename}?v={expected}" in body
    # Ensure no legacy integer-only ?v=34 style tags remain on core assets
    assert not re.search(r"/ui/static/ui\.css\?v=\d{1,3}\"", body)

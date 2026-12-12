"""Playwright headless-Chromium E2E tests for real DOM, ui.js, HTMX, SSE, and A11Y flows."""

import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
import pytest
import respx
import uvicorn

from llm_proxy.config import Settings
from llm_proxy.models import InstanceUpsertRequest
from llm_proxy.server import create_app
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _running_isolated_server(
    *,
    settings: Settings,
    db: FakeDatabase,
    pm: FakePowerManager,
    batch_enqueue: FakeBatchEnqueue,
    http_client: httpx.AsyncClient,
) -> Iterator[str]:
    """Run an isolated FastAPI + UI app on an ephemeral localhost port for Playwright."""
    port = _free_port()
    app = create_app(
        settings=settings,
        db=db,
        power_manager=pm,
        http_client=http_client,
        batch_enqueue_fn=batch_enqueue,
        mount_ui_app=True,
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=0.5) as r:
                if r.status == 200:
                    break
        except (urllib.error.URLError, OSError):
            time.sleep(0.05)
    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.e2e
@respx.mock
async def test_playwright_chat_harness_sse_export_rename_mobile_and_nodes_modal(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Verify real browser JS/HTMX/SSE/A11Y behavior on desktop and mobile viewports."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright

    await fake_db.upsert_instance(
        "browser-vllm",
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
            content=(
                b'data: {"choices":[{"delta":{"content":"Playwright reply!"}}]}\n\n'
                b"data: [DONE]\n\n"
            ),
        )
    )

    ui_settings = test_settings.model_copy(update={"ui_require_auth": False})
    async with httpx.AsyncClient() as upstream:
        with _running_isolated_server(
            settings=ui_settings,
            db=fake_db,
            pm=fake_power_manager,
            batch_enqueue=fake_batch_enqueue,
            http_client=upstream,
        ) as base_url:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch()
                try:
                    page = await browser.new_page(viewport={"width": 1280, "height": 800})
                    page_errors: list[str] = []
                    page.on("pageerror", lambda err: page_errors.append(str(err)))

                    await page.goto(f"{base_url}/ui/?tab=chat", wait_until="networkidle")
                    assert await page.locator("#chat-panel").is_visible()
                    no_overflow = await page.evaluate(
                        "document.documentElement.scrollWidth <= window.innerWidth"
                    )
                    assert no_overflow

                    # Toggle Harness drawer above composer
                    harness_btn = page.locator("#chat-harness-toggle")
                    await harness_btn.click()
                    assert await harness_btn.get_attribute("aria-expanded") == "true"
                    assert await page.locator("#chat-harness-drawer").is_visible()

                    # Send chat message and verify SSE reply + inline node badge
                    await page.fill("#chat_input", "Hello browser")
                    await page.click("#chat-send-btn")
                    await page.wait_for_selector("text=Playwright reply!", timeout=5000)
                    badge_text = await page.locator(".chat-node-badge").last.inner_text()
                    assert "gpu-1" in badge_text

                    # Export dropdown opens and closes on Escape
                    export_menu = page.locator("#chat-export-menu")
                    await export_menu.locator("summary").click()
                    assert await page.locator("#chat-export-md").is_visible()
                    await page.keyboard.press("Escape")
                    assert not await page.locator("#chat-export-md").is_visible()

                    # Inline sidebar rename (replaces window.prompt)
                    await page.locator(".sidebar-chat-rename").first.click()
                    rename_input = page.locator(".sidebar-rename-input")
                    await rename_input.fill("Renamed Browser Chat")
                    await rename_input.press("Enter")
                    await page.wait_for_selector("text=Renamed Browser Chat", timeout=5000)

                    # Mobile viewport: sidebar inert + Escape restores focus to #sidebar-toggle
                    await page.set_viewport_size({"width": 390, "height": 844})
                    await page.wait_for_timeout(100)
                    assert await page.locator("#app-sidebar").evaluate("el => el.inert") is True
                    await page.click("#sidebar-toggle")
                    assert await page.locator("#app-sidebar").evaluate("el => el.inert") is False
                    await page.keyboard.press("Escape")
                    assert await page.locator("#app-sidebar").evaluate("el => el.inert") is True
                    focused_id = await page.evaluate("document.activeElement && document.activeElement.id")
                    assert focused_id == "sidebar-toggle"

                    # Nodes tab: open Add Node modal and test expected failure on invalid host
                    await page.set_viewport_size({"width": 1280, "height": 800})
                    await page.goto(f"{base_url}/ui/?tab=nodes", wait_until="networkidle")
                    await page.click("button.fab")
                    assert await page.locator("#node-modal").evaluate("el => el.open") is True
                    await page.fill("#node_name", "bad-host-node")
                    await page.fill("#host", "invalid host!")
                    await page.click("#node-form button[type='submit']")
                    await page.wait_for_selector("#node-modal .alert-error", timeout=5000)

                    assert page_errors == []
                finally:
                    await browser.close()


@pytest.mark.e2e
async def test_playwright_ui_validation_tabs_alerts_layout_and_a11y(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Validate all UI tabs for zero console/asset errors, alert guards, layout, and A11Y."""
    from playwright.async_api import async_playwright

    await fake_db.upsert_instance(
        "ui-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    ui_settings = test_settings.model_copy(update={"ui_require_auth": False})
    async with httpx.AsyncClient() as upstream:
        with _running_isolated_server(
            settings=ui_settings,
            db=fake_db,
            pm=fake_power_manager,
            batch_enqueue=fake_batch_enqueue,
            http_client=upstream,
        ) as base_url:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                context = await browser.new_context(viewport={"width": 1280, "height": 800})
                page = await context.new_page()
                page_errors: list[str] = []
                console_errors: list[str] = []
                asset_errors: list[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text)
                    if msg.type == "error"
                    else None,
                )
                page.on(
                    "response",
                    lambda resp: asset_errors.append(f"{resp.status} {resp.url}")
                    if "/ui/static/" in resp.url and resp.status >= 400
                    else None,
                )
                try:
                    # 1. Visit every tab on desktop & mobile: zero horizontal overflow & valid heading
                    for tab_name in ("chat", "nodes", "requests", "batch", "mcp", "notebooks"):
                        await page.set_viewport_size({"width": 1280, "height": 800})
                        await page.goto(f"{base_url}/ui/?tab={tab_name}", wait_until="networkidle")
                        assert await page.locator(".alert:visible").count() == 0, (
                            f"Unexpected visible alert on initial {tab_name} load"
                        )
                        assert await page.locator("h1").count() >= 1, (
                            f"Missing <h1> on {tab_name} tab"
                        )
                        overflow_desktop = await page.evaluate(
                            "document.documentElement.scrollWidth > window.innerWidth"
                        )
                        assert not overflow_desktop, f"Horizontal overflow on desktop {tab_name}"

                        await page.set_viewport_size({"width": 390, "height": 844})
                        overflow_mobile = await page.evaluate(
                            "document.documentElement.scrollWidth > window.innerWidth"
                        )
                        assert not overflow_mobile, f"Horizontal overflow on mobile {tab_name}"
                        toggle_box = await page.locator("#sidebar-toggle").bounding_box()
                        assert toggle_box is not None and toggle_box["height"] >= 44

                    # 2. MCP Tools tab: HTMX save -> .alert-success, invalid loopback URL -> .alert-error
                    await page.set_viewport_size({"width": 1280, "height": 800})
                    await page.goto(f"{base_url}/ui/?tab=mcp", wait_until="networkidle")
                    await page.fill("#mcp-panel input[name='server_name']", "infravision")
                    await page.fill(
                        "#mcp-panel input[name='base_url']", "http://192.168.1.50:8080/mcp"
                    )
                    await page.click("#mcp-panel button[type='submit']")
                    await page.wait_for_selector("#mcp-panel .alert-success", timeout=5000)

                    await page.fill("#mcp-panel input[name='server_name']", "bad-loopback")
                    await page.fill(
                        "#mcp-panel input[name='base_url']", "http://127.0.0.1:8080/mcp"
                    )
                    await page.click("#mcp-panel button[type='submit']")
                    await page.wait_for_selector("#mcp-panel .alert-error", timeout=5000)

                    # 3. Notebooks tab: create notebook + add source + save note in 3-pane workspace
                    await page.goto(f"{base_url}/ui/?tab=notebooks", wait_until="networkidle")
                    await page.fill("#notebooks-panel input[name='title']", "Research Notebook")
                    await page.click("#notebooks-panel button:has-text('New Notebook')")
                    await page.wait_for_selector("#notebooks-panel .alert-success", timeout=5000)

                    await page.fill(
                        "#notebooks-panel input[name='title'][placeholder='Spec, roadmap, or paper']",
                        "Aldervale Spec",
                    )
                    await page.fill(
                        "#notebooks-panel textarea[name='document_text']",
                        "Northern harbor city.",
                    )
                    await page.click("#notebooks-panel button:has-text('Add Source')")
                    await page.wait_for_selector("text=Aldervale Spec", timeout=5000)

                    await page.fill(
                        "#notebooks-panel input[name='title'][placeholder='Note title']",
                        "Key Takeaway",
                    )
                    await page.fill(
                        "#notebooks-panel textarea[placeholder='Save a key takeaway…']",
                        "Harbor city note.",
                    )
                    await page.click("#notebooks-panel button:has-text('Save Note')")
                    await page.wait_for_selector("text=Key Takeaway", timeout=5000)

                    # 4. Unified sidebar: + New dropdown -> Escape/focus + New Notebook + rename
                    await page.goto(f"{base_url}/ui/?tab=chat", wait_until="networkidle")
                    new_summary = page.locator("#sidebar-new-menu > summary")
                    new_summary_box = await new_summary.bounding_box()
                    assert new_summary_box is not None and new_summary_box["height"] >= 44

                    await new_summary.click()
                    assert await page.locator("#sidebar-chats .new-notebook-btn").is_visible()
                    await page.keyboard.press("Escape")
                    assert not await page.locator("#sidebar-chats .new-notebook-btn").is_visible()
                    assert await page.evaluate(
                        "document.activeElement && document.activeElement.tagName === 'SUMMARY' && document.activeElement.closest('#sidebar-new-menu') !== null"
                    ) is True

                    await new_summary.click()
                    await page.click("#sidebar-chats .new-notebook-btn")
                    await page.wait_for_selector("#notebooks-panel", timeout=5000)
                    await page.wait_for_selector("#sidebar-chats .sidebar-notebook-link", timeout=5000)
                    assert "tab=notebooks&notebook_id=" in page.url

                    await page.locator("#sidebar-chats .sidebar-notebook-rename").first.click()
                    nb_rename_input = page.locator("#sidebar-chats .sidebar-rename-input")
                    await nb_rename_input.fill("Sidebar Renamed Notebook")
                    await nb_rename_input.press("Enter")
                    await page.wait_for_selector(
                        "#sidebar-chats .sidebar-notebook-link:has-text('Sidebar Renamed Notebook')",
                        timeout=5000,
                    )

                    overflow_nb = await page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth"
                    )
                    assert not overflow_nb

                    await page.set_viewport_size({"width": 390, "height": 844})
                    overflow_nb_mobile = await page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth"
                    )
                    assert not overflow_nb_mobile
                    await page.set_viewport_size({"width": 1280, "height": 800})

                    # 5. All visible form controls have accessible label or aria-label
                    unlabelled = await page.evaluate(
                        """() => {
                            const els = document.querySelectorAll('button, input, select, textarea');
                            const bad = [];
                            for (const el of els) {
                                if (el.type === 'hidden' || el.offsetParent === null) continue;
                                const hasAria = el.getAttribute('aria-label') || el.getAttribute('aria-labelledby');
                                const hasLabel = el.closest('label') || (el.id && document.querySelector(`label[for="${el.id}"]`));
                                const hasText = (el.tagName === 'BUTTON' || el.tagName === 'SUMMARY') && el.innerText.trim().length > 0;
                                if (!hasAria && !hasLabel && !hasText) bad.push(el.outerHTML.slice(0, 80));
                            }
                            return bad;
                        }"""
                    )
                    assert unlabelled == [], f"Unlabelled interactive elements: {unlabelled}"

                    assert page_errors == []
                    assert console_errors == []
                    assert asset_errors == []
                finally:
                    await browser.close()

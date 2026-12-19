"""Playwright headless-Chromium E2E tests for real DOM, ui.js, HTMX, SSE, and A11Y flows."""

import asyncio
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
import respx
import uvicorn

from llm_proxy.config import Settings
from llm_proxy.models import (
    InstanceUpsertRequest,
    NotebookSourceCreateRequest,
    NotebookUpsertRequest,
)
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
                    page = await browser.new_page(
                        viewport={"width": 1280, "height": 800}
                    )
                    page_errors: list[str] = []
                    page.on("pageerror", lambda err: page_errors.append(str(err)))

                    await page.goto(
                        f"{base_url}/ui/?tab=chat", wait_until="networkidle"
                    )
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
                    badge_text = await page.locator(
                        ".chat-node-badge"
                    ).last.inner_text()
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
                    await page.wait_for_selector(
                        "text=Renamed Browser Chat", timeout=5000
                    )

                    # Mobile viewport: sidebar inert + Escape restores focus to #sidebar-toggle
                    await page.set_viewport_size({"width": 390, "height": 844})
                    await page.wait_for_timeout(100)
                    assert (
                        await page.locator("#app-sidebar").evaluate("el => el.inert")
                        is True
                    )
                    await page.click("#sidebar-toggle")
                    assert (
                        await page.locator("#app-sidebar").evaluate("el => el.inert")
                        is False
                    )
                    await page.keyboard.press("Escape")
                    assert (
                        await page.locator("#app-sidebar").evaluate("el => el.inert")
                        is True
                    )
                    focused_id = await page.evaluate(
                        "document.activeElement && document.activeElement.id"
                    )
                    assert focused_id == "sidebar-toggle"

                    # Nodes tab: open Add Node modal and test expected failure on invalid host
                    await page.set_viewport_size({"width": 1280, "height": 800})
                    await page.goto(
                        f"{base_url}/ui/?tab=nodes", wait_until="networkidle"
                    )
                    await page.click("button.fab")
                    assert (
                        await page.locator("#node-modal").evaluate("el => el.open")
                        is True
                    )
                    await page.fill("#node_name", "bad-host-node")
                    await page.fill("#host", "invalid host!")
                    await page.click("#node-form button[type='submit']")
                    await page.wait_for_selector(
                        "#node-modal .alert-error", timeout=5000
                    )

                    assert page_errors == []
                finally:
                    await browser.close()


async def _assert_chat_viewport_anchored_helper(page: Any, *, label: str) -> None:
    """Assert topbar and bottom composer (with model selector) stay anchored while #chat-messages scrolls."""
    for vp_name, width, height in (("desktop", 1280, 800), ("mobile", 390, 844)):
        await page.set_viewport_size({"width": width, "height": height})
        metrics = await page.evaluate(
            """() => {
                const thread = document.getElementById('chat-messages');
                const model = document.getElementById('chat_model');
                const input = document.getElementById('chat_input');
                const form = document.getElementById('chat-form');
                const topbar = document.querySelector('.chat-viewport .chat-topbar');
                if (!thread || !model || !input || !form || !topbar) {
                    return { missing: true };
                }
                const pill = form.querySelector('.chat-composer-pill');
                const toolbar = form.querySelector('.chat-composer-toolbar');
                const sendBtn = document.getElementById('chat-send-btn');
                const toggle = document.getElementById('sidebar-toggle');
                const heading = document.getElementById('notebook-title-heading');
                const style = getComputedStyle(thread);
                const vh = window.innerHeight;
                const vw = window.innerWidth;
                const snap = () => {
                    const m = model.getBoundingClientRect();
                    const t = thread.getBoundingClientRect();
                    const i = input.getBoundingClientRect();
                    const f = form.getBoundingClientRect();
                    const tb = topbar.getBoundingClientRect();
                    const p = pill ? pill.getBoundingClientRect() : null;
                    const tr = toolbar ? toolbar.getBoundingClientRect() : null;
                    const sb = sendBtn ? sendBtn.getBoundingClientRect() : null;
                    const tg = toggle ? toggle.getBoundingClientRect() : null;
                    const hd = heading ? heading.getBoundingClientRect() : null;
                    return {
                        topbarTop: tb.top,
                        topbarBottom: tb.bottom,
                        topbarLeft: tb.left,
                        topbarRight: tb.right,
                        toggleRight: tg ? tg.right : null,
                        toggleHeight: tg ? tg.height : null,
                        titleLeft: hd ? hd.left : null,
                        modelTop: m.top,
                        modelBottom: m.bottom,
                        modelLeft: m.left,
                        modelRight: m.right,
                        modelWidth: m.width,
                        modelInForm: Boolean(form.contains(model)),
                        pillLeft: p ? p.left : null,
                        pillRight: p ? p.right : null,
                        toolbarLeft: tr ? tr.left : null,
                        toolbarRight: tr ? tr.right : null,
                        sendLeft: sb ? sb.left : null,
                        sendRight: sb ? sb.right : null,
                        sendWidth: sb ? sb.width : null,
                        threadTop: t.top,
                        threadBottom: t.bottom,
                        threadHeight: t.height,
                        inputTop: i.top,
                        inputBottom: i.bottom,
                        formTop: f.top,
                        formBottom: f.bottom,
                        scrollTop: thread.scrollTop,
                        scrollHeight: thread.scrollHeight,
                        clientHeight: thread.clientHeight,
                        docScrollWidth: document.documentElement.scrollWidth,
                        docScrollHeight: document.documentElement.scrollHeight,
                        vw,
                        vh,
                    };
                };
                thread.scrollTop = 0;
                const atTop = snap();
                thread.scrollTop = thread.scrollHeight;
                const atBottom = snap();
                thread.scrollTop = 0;
                const backToTop = snap();
                return {
                    missing: false,
                    hasLegacyTopbar: Boolean(document.querySelector('header.topbar')),
                    overflowY: style.overflowY,
                    atTop,
                    atBottom,
                    backToTop,
                };
            }"""
        )
        assert not metrics.get("missing"), (
            f"Missing chat elements on {label} ({vp_name})"
        )
        assert not metrics.get("hasLegacyTopbar"), (
            f"Legacy header.topbar should not exist on {label} ({vp_name})"
        )
        assert metrics["overflowY"] in ("auto", "scroll"), (
            f"Expected scrollable #chat-messages on {label} ({vp_name}), got {metrics['overflowY']}"
        )
        at_top = metrics["atTop"]
        at_bottom = metrics["atBottom"]
        back_top = metrics["backToTop"]
        assert at_top["scrollHeight"] > at_top["clientHeight"], (
            f"Expected #chat-messages vertical overflow on {label} ({vp_name}): "
            f"{at_top['scrollHeight']} <= {at_top['clientHeight']}"
        )
        assert at_bottom["scrollTop"] > 0, (
            f"Expected #chat-messages scrollTop to advance on {label} ({vp_name})"
        )
        assert back_top["scrollTop"] == 0

        for phase_name, snap in (
            ("top", at_top),
            ("bottom", at_bottom),
            ("reset", back_top),
        ):
            assert snap["docScrollWidth"] <= snap["vw"], (
                f"Horizontal overflow on {label} ({vp_name}/{phase_name})"
            )
            assert snap["docScrollHeight"] <= snap["vh"] + 1, (
                f"Outer document overflowed vertically on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["topbarTop"] >= -0.5, (
                f".chat-topbar clipped above viewport on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["topbarBottom"] <= snap["threadTop"] + 1.0, (
                f".chat-topbar not anchored above #chat-messages on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["threadHeight"] >= 80, (
                f"#chat-messages collapsed on {label} ({vp_name}/{phase_name}): {snap}"
            )
            if vp_name == "mobile":
                assert snap["topbarTop"] <= 1.0, (
                    f".chat-topbar should start at top of viewport on mobile {label} ({phase_name}): {snap}"
                )
                assert (
                    snap["toggleHeight"] is not None and snap["toggleHeight"] >= 44
                ), f"#sidebar-toggle must be >=44px on mobile {label}: {snap}"
                if label == "notebook_chat":
                    assert snap["topbarBottom"] <= 68.0, (
                        f"Expected single-row mobile notebook topbar (<=68px) ({phase_name}): {snap}"
                    )
                    assert snap["threadHeight"] >= 580, (
                        f"Expected full mobile vertical thread height (>=580px) on notebook_chat ({phase_name}): {snap}"
                    )
                    if snap["titleLeft"] is not None:
                        assert snap["toggleRight"] <= snap["titleLeft"] + 1.0, (
                            f"#sidebar-toggle overlapped #notebook-title-heading on mobile ({phase_name}): {snap}"
                        )
            assert snap["threadBottom"] <= snap["inputTop"] + 1.0, (
                f"#chat-messages overlapped #chat_input on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["modelInForm"] is True, (
                f"#chat_model should live inside #chat-form on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["threadBottom"] <= snap["modelTop"] + 1.0, (
                f"#chat-messages overlapped #chat_model on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["inputBottom"] <= snap["modelTop"] + 2.0, (
                f"#chat_model not placed in composer toolbar below #chat_input on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["modelTop"] >= snap["formTop"] - 1.0, (
                f"#chat_model above #chat-form on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["modelBottom"] <= snap["formBottom"] + 1.0, (
                f"#chat_model extends past #chat-form on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["inputBottom"] <= snap["vh"] + 0.5, (
                f"#chat_input clipped below viewport on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["modelBottom"] <= snap["vh"] + 0.5, (
                f"#chat_model clipped below viewport on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert snap["vh"] - 16 <= snap["formBottom"] <= snap["vh"] + 1, (
                f"#chat-form not anchored at bottom edge on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert (
                snap["topbarLeft"] >= -0.5 and snap["topbarRight"] <= snap["vw"] + 0.5
            ), (
                f".chat-topbar overflowed horizontally on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert (
                snap["pillLeft"] is not None
                and snap["pillLeft"] >= -0.5
                and snap["pillRight"] <= snap["vw"] + 0.5
            ), (
                f".chat-composer-pill overflowed viewport width on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert (
                snap["toolbarLeft"] is not None
                and snap["toolbarLeft"] >= -0.5
                and snap["toolbarRight"] <= snap["vw"] + 0.5
            ), (
                f".chat-composer-toolbar overflowed viewport width on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert (
                snap["modelLeft"] >= -0.5 and snap["modelRight"] <= snap["vw"] + 0.5
            ), (
                f"#chat_model overflowed viewport width on {label} ({vp_name}/{phase_name}): {snap}"
            )
            max_model_w = 175.0 if vp_name == "mobile" else 205.0
            assert snap["modelWidth"] <= max_model_w, (
                f"#chat_model width ({snap['modelWidth']}) exceeded compact bound ({max_model_w}) on {label} ({vp_name}/{phase_name}): {snap}"
            )
            assert (
                snap["sendLeft"] is not None
                and snap["sendLeft"] >= -0.5
                and snap["sendRight"] <= snap["vw"] + 0.5
                and snap["sendWidth"] >= 34
            ), (
                f"#chat-send-btn clipped/missing horizontally on {label} ({vp_name}/{phase_name}): {snap}"
            )

        assert abs(at_bottom["topbarTop"] - at_top["topbarTop"]) <= 1.0, (
            f".chat-topbar moved during scroll on {label} ({vp_name}): {at_top} vs {at_bottom}"
        )
        assert abs(at_bottom["modelTop"] - at_top["modelTop"]) <= 1.0, (
            f"#chat_model moved during scroll on {label} ({vp_name}): {at_top} vs {at_bottom}"
        )
        assert abs(at_bottom["inputTop"] - at_top["inputTop"]) <= 1.0, (
            f"#chat_input moved during scroll on {label} ({vp_name}): {at_top} vs {at_bottom}"
        )
    await page.set_viewport_size({"width": 1280, "height": 800})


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
    await fake_db.upsert_instance(
        "ui-long-gguf",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name=(
                "DavidAU/Qwen3.5-9B-The-Defiant-Fable-Uncensored-Heretic-"
                "NEO-IMATRIX-MAX-MTP-GGUF:Q4_K_M"
            ),
            llm_base_url="http://192.168.1.150:9931",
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
                context = await browser.new_context(
                    viewport={"width": 1280, "height": 800}
                )
                page = await context.new_page()
                page_errors: list[str] = []
                console_errors: list[str] = []
                asset_errors: list[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on(
                    "console",
                    lambda msg: (
                        console_errors.append(msg.text) if msg.type == "error" else None
                    ),
                )
                page.on(
                    "response",
                    lambda resp: (
                        asset_errors.append(f"{resp.status} {resp.url}")
                        if "/ui/static/" in resp.url and resp.status >= 400
                        else None
                    ),
                )
                try:
                    # 1. Visit every tab on desktop & mobile: zero horizontal overflow & valid heading
                    for tab_name in (
                        "chat",
                        "nodes",
                        "requests",
                        "batch",
                        "mcp",
                        "notebooks",
                        "settings",
                    ):
                        await page.set_viewport_size({"width": 1280, "height": 800})
                        await page.goto(
                            f"{base_url}/ui/?tab={tab_name}", wait_until="networkidle"
                        )
                        assert await page.locator(".alert:visible").count() == 0, (
                            f"Unexpected visible alert on initial {tab_name} load"
                        )
                        assert await page.locator("h1").count() >= 1, (
                            f"Missing <h1> on {tab_name} tab"
                        )
                        overflow_desktop = await page.evaluate(
                            "document.documentElement.scrollWidth > window.innerWidth"
                        )
                        assert not overflow_desktop, (
                            f"Horizontal overflow on desktop {tab_name}"
                        )

                        await page.set_viewport_size({"width": 390, "height": 844})
                        overflow_mobile = await page.evaluate(
                            "document.documentElement.scrollWidth > window.innerWidth"
                        )
                        assert not overflow_mobile, (
                            f"Horizontal overflow on mobile {tab_name}"
                        )
                        toggle_box = await page.locator(
                            "#sidebar-toggle"
                        ).bounding_box()
                        assert toggle_box is not None and toggle_box["height"] >= 44

                    # 2. MCP Tools tab: HTMX save -> .alert-success, invalid loopback URL -> .alert-error
                    await page.set_viewport_size({"width": 1280, "height": 800})
                    await page.goto(f"{base_url}/ui/?tab=mcp", wait_until="networkidle")
                    await page.fill(
                        "#mcp-panel input[name='server_name']", "infravision"
                    )
                    await page.fill(
                        "#mcp-panel input[name='base_url']",
                        "http://192.168.1.50:8080/mcp",
                    )
                    await page.click("#mcp-panel button[type='submit']")
                    await page.wait_for_selector(
                        "#mcp-panel .alert-success", timeout=5000
                    )

                    await page.fill(
                        "#mcp-panel input[name='server_name']", "bad-loopback"
                    )
                    await page.fill(
                        "#mcp-panel input[name='base_url']", "http://127.0.0.1:8080/mcp"
                    )
                    await page.click("#mcp-panel button[type='submit']")
                    await page.wait_for_selector(
                        "#mcp-panel .alert-error", timeout=5000
                    )

                    # 3. Notebooks tab: create notebook + navigate sidebar child nodes (Sources & Notes)
                    await page.goto(
                        f"{base_url}/ui/?tab=notebooks", wait_until="networkidle"
                    )
                    await page.fill(
                        "#notebooks-panel input[name='title']", "Research Notebook"
                    )
                    await page.click("#notebooks-panel button:has-text('New Notebook')")
                    await page.wait_for_selector(
                        "#notebooks-panel .alert-success", timeout=5000
                    )

                    # Notes chip is removed from bottom composer; Sources & Notes live in collapsible right sidebar
                    assert (
                        await page.locator(
                            "#chat-form button:has-text('Notes')"
                        ).count()
                        == 0
                    )
                    right_state = await page.evaluate(
                        """() => {
                            const toggle = document.getElementById('notebook-right-toggle');
                            const aside = document.getElementById('notebook-right-sidebar');
                            return {
                                expanded: toggle ? toggle.getAttribute('aria-expanded') : null,
                                openClass: aside ? aside.classList.contains('open') : null,
                                inert: aside ? Boolean(aside.inert) : null,
                                hidden: aside ? aside.getAttribute('aria-hidden') : null,
                            };
                        }"""
                    )
                    assert right_state == {
                        "expanded": "false",
                        "openClass": False,
                        "inert": True,
                        "hidden": "true",
                    }

                    await page.click("#notebook-right-toggle")
                    await page.wait_for_selector(
                        "#notebook-right-sidebar.open", timeout=5000
                    )
                    right_open_state = await page.evaluate(
                        """() => {
                            const toggle = document.getElementById('notebook-right-toggle');
                            const aside = document.getElementById('notebook-right-sidebar');
                            return {
                                expanded: toggle ? toggle.getAttribute('aria-expanded') : null,
                                inert: aside ? Boolean(aside.inert) : null,
                                hidden: aside ? aside.getAttribute('aria-hidden') : null,
                                scrollWidth: document.documentElement.scrollWidth,
                                innerWidth: window.innerWidth,
                                scrollHeight: document.documentElement.scrollHeight,
                                innerHeight: window.innerHeight,
                            };
                        }"""
                    )
                    assert right_open_state["expanded"] == "true"
                    assert right_open_state["inert"] is False
                    assert right_open_state["hidden"] == "false"
                    assert (
                        right_open_state["scrollWidth"]
                        <= right_open_state["innerWidth"]
                    )
                    assert (
                        right_open_state["scrollHeight"]
                        <= right_open_state["innerHeight"] + 1
                    )
                    assert await page.locator(
                        "#notebook-right-pane-sources"
                    ).is_visible()
                    assert not await page.locator(
                        "#notebook-right-pane-notes"
                    ).is_visible()

                    await page.click("#notebook-right-tab-notes")
                    assert await page.locator("#notebook-right-pane-notes").is_visible()
                    assert not await page.locator(
                        "#notebook-right-pane-sources"
                    ).is_visible()
                    assert (
                        await page.locator("#notebook-right-tab-notes").get_attribute(
                            "aria-selected"
                        )
                        == "true"
                    )
                    assert await page.locator("#chat-messages").count() == 1

                    await page.click("#notebook-right-tab-sources")
                    assert await page.locator(
                        "#notebook-right-pane-sources"
                    ).is_visible()

                    await page.keyboard.press("Escape")
                    await page.wait_for_function(
                        "() => { const a = document.getElementById('notebook-right-sidebar'); return a && !a.classList.contains('open') && Boolean(a.inert); }",
                        timeout=5000,
                    )
                    assert (
                        await page.evaluate(
                            "document.activeElement && document.activeElement.id"
                        )
                        == "notebook-right-toggle"
                    )

                    await page.set_viewport_size({"width": 390, "height": 844})
                    await page.click("#notebook-right-toggle")
                    await page.wait_for_selector(
                        "#notebook-right-sidebar.open", timeout=5000
                    )
                    await page.wait_for_selector(
                        "#notebook-right-backdrop.open", timeout=5000
                    )
                    assert not await page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth"
                    )
                    await page.click("#notebook-right-close")
                    await page.wait_for_function(
                        "() => { const a = document.getElementById('notebook-right-sidebar'); return a && !a.classList.contains('open') && Boolean(a.inert); }",
                        timeout=5000,
                    )
                    assert (
                        await page.evaluate(
                            "document.activeElement && document.activeElement.id"
                        )
                        == "notebook-right-toggle"
                    )
                    assert not await page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth"
                    )
                    await page.set_viewport_size({"width": 1280, "height": 800})

                    await page.click(
                        "#sidebar-chats .sidebar-notebook-child:has-text('Sources')"
                    )
                    await page.wait_for_selector(
                        "#notebooks-panel input[name='title'][placeholder='Spec, roadmap, or paper']",
                        timeout=5000,
                    )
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

                    await page.click("button[aria-label='View source Aldervale Spec']")
                    await page.wait_for_selector(
                        "#notebook-source-viewer:has-text('Northern harbor city.')",
                        timeout=5000,
                    )
                    await page.click(
                        "#notebook-source-viewer summary:has-text('Edit Source')"
                    )
                    await page.wait_for_selector(
                        "#notebook-source-viewer .code-editor-gutter",
                        timeout=5000,
                    )
                    await page.fill(
                        "#notebook-source-viewer textarea[name='content']",
                        "# Solar Beacons\n\nNorthern harbor city with `solar` beacons.",
                    )
                    await page.wait_for_selector(
                        "#notebook-source-viewer .code-editor-highlight .tok-heading",
                        timeout=5000,
                    )
                    await page.click(
                        "#notebook-source-viewer button:has-text('Save Changes')"
                    )
                    await page.wait_for_selector(
                        "#notebooks-panel .alert-success", timeout=5000
                    )

                    # Dismissing source delete confirmation preserves the source
                    src_dialogs: list[str] = []

                    async def _dismiss_src_dialog(dialog) -> None:
                        src_dialogs.append(dialog.message)
                        await dialog.dismiss()

                    page.once("dialog", _dismiss_src_dialog)
                    await page.click(
                        "button[aria-label='Remove source Aldervale Spec']"
                    )
                    await page.wait_for_timeout(150)
                    assert len(src_dialogs) == 1 and "Aldervale Spec" in src_dialogs[0]
                    assert await page.locator("text=Aldervale Spec").first.is_visible()

                    await page.click(
                        "#sidebar-chats .sidebar-notebook-child:has-text('Notes')"
                    )
                    await page.wait_for_selector(
                        "#notebooks-panel input[name='title'][placeholder='Note title']",
                        timeout=5000,
                    )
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

                    # Dismissing note delete confirmation preserves the note
                    note_dialogs: list[str] = []

                    async def _dismiss_note_dialog(dialog) -> None:
                        note_dialogs.append(dialog.message)
                        await dialog.dismiss()

                    page.once("dialog", _dismiss_note_dialog)
                    await page.click("button[aria-label='Delete note Key Takeaway']")
                    await page.wait_for_timeout(150)
                    assert len(note_dialogs) == 1 and "Key Takeaway" in note_dialogs[0]
                    assert await page.locator("text=Key Takeaway").first.is_visible()

                    # 4. Unified sidebar: + New dropdown -> Escape/focus + New Notebook + rename
                    await page.goto(
                        f"{base_url}/ui/?tab=chat", wait_until="networkidle"
                    )
                    new_summary = page.locator("#sidebar-new-menu > summary")
                    new_summary_box = await new_summary.bounding_box()
                    assert (
                        new_summary_box is not None and new_summary_box["height"] >= 44
                    )

                    await new_summary.click()
                    assert await page.locator(
                        "#sidebar-chats .new-notebook-btn"
                    ).is_visible()
                    await page.keyboard.press("Escape")
                    assert not await page.locator(
                        "#sidebar-chats .new-notebook-btn"
                    ).is_visible()
                    assert (
                        await page.evaluate(
                            "document.activeElement && document.activeElement.tagName === 'SUMMARY' && document.activeElement.closest('#sidebar-new-menu') !== null"
                        )
                        is True
                    )

                    await new_summary.click()
                    await page.click("#sidebar-chats .new-notebook-btn")
                    await page.wait_for_selector("#notebooks-panel", timeout=5000)
                    await page.wait_for_selector(
                        "#sidebar-chats .sidebar-notebook-link", timeout=5000
                    )
                    assert "tab=notebooks&notebook_id=" in page.url

                    assert (
                        await page.locator(
                            "#sidebar-chats .sidebar-notebook-rename svg"
                        ).count()
                        >= 1
                    )
                    assert (
                        await page.locator(
                            "#sidebar-chats .sidebar-chat-del svg"
                        ).count()
                        >= 1
                    )

                    await page.locator(
                        "#sidebar-chats .sidebar-notebook-rename"
                    ).first.click()
                    nb_rename_input = page.locator(
                        "#sidebar-chats .sidebar-rename-input"
                    )
                    await nb_rename_input.fill("Sidebar Renamed Notebook")
                    await nb_rename_input.press("Enter")
                    await page.wait_for_selector(
                        "#sidebar-chats .sidebar-notebook-link:has-text('Sidebar Renamed Notebook')",
                        timeout=5000,
                    )
                    await page.wait_for_selector(
                        "#notebook-title-heading:has-text('Sidebar Renamed Notebook')",
                        timeout=5000,
                    )

                    # Top notebook admin controls are removed once a notebook is active
                    assert await page.locator("#notebook-delete-btn").count() == 0
                    assert (
                        await page.locator(
                            "#notebooks-panel input[placeholder='New notebook title…']"
                        ).count()
                        == 0
                    )

                    # Dismissing notebook delete confirmation from sidebar icon preserves notebook
                    nb_sidebar_dialogs: list[str] = []

                    async def _dismiss_nb_sidebar(dialog) -> None:
                        nb_sidebar_dialogs.append(dialog.message)
                        await dialog.dismiss()

                    page.once("dialog", _dismiss_nb_sidebar)
                    await page.click(
                        "#sidebar-chats .sidebar-notebook-item:has-text('Sidebar Renamed Notebook') .sidebar-chat-del"
                    )
                    await page.wait_for_timeout(150)
                    assert (
                        len(nb_sidebar_dialogs) == 1
                        and "Sidebar Renamed Notebook" in nb_sidebar_dialogs[0]
                    )
                    assert await page.locator(
                        "#sidebar-chats .sidebar-notebook-link:has-text('Sidebar Renamed Notebook')"
                    ).is_visible()

                    # Create a temporary notebook, dismiss then accept delete confirmation via sidebar icon
                    await page.click("#sidebar-new-menu > summary")
                    await page.click("#sidebar-chats .new-notebook-btn")
                    await page.wait_for_selector(
                        "#notebook-title-heading:has-text('New Notebook')",
                        timeout=5000,
                    )
                    temp_dismiss_dialogs: list[str] = []

                    async def _dismiss_temp_nb(dialog) -> None:
                        temp_dismiss_dialogs.append(dialog.message)
                        await dialog.dismiss()

                    page.once("dialog", _dismiss_temp_nb)
                    await page.click(
                        "#sidebar-chats .sidebar-notebook-item:has-text('New Notebook') .sidebar-chat-del"
                    )
                    await page.wait_for_timeout(150)
                    assert len(temp_dismiss_dialogs) == 1
                    assert await page.locator(
                        "#sidebar-chats .sidebar-notebook-link:has-text('New Notebook')"
                    ).is_visible()

                    temp_nb_dialogs: list[str] = []

                    async def _accept_temp_nb(dialog) -> None:
                        temp_nb_dialogs.append(dialog.message)
                        await dialog.accept()

                    page.once("dialog", _accept_temp_nb)
                    await page.click(
                        "#sidebar-chats .sidebar-notebook-item:has-text('New Notebook') .sidebar-chat-del"
                    )
                    await page.wait_for_selector(
                        "#notebooks-panel .alert-success:has-text('Deleted notebook.')",
                        timeout=5000,
                    )
                    assert len(temp_nb_dialogs) == 1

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

                    # 4b. Chat-to-Notebook flows: Escape focus restoration, save chat as source, move chat, switch, + New Chat, detach
                    nb_conv = await fake_db.create_conversation(
                        title="Standalone Spec Chat", model="qwen-32b"
                    )
                    await fake_db.add_chat_message(
                        nb_conv.id,
                        role="user",
                        content="Summarize node wake latency target.",
                        model="qwen-32b",
                    )
                    await fake_db.add_chat_message(
                        nb_conv.id,
                        role="assistant",
                        content="Target wake latency is under 15 seconds.",
                        model="qwen-32b",
                    )
                    await fake_db.create_conversation(
                        title="Second Standalone Chat", model="qwen-32b"
                    )
                    await page.goto(
                        f"{base_url}/ui/?tab=chat&conversation_id={nb_conv.id}",
                        wait_until="networkidle",
                    )
                    nb_menu_summary = page.locator("#chat-notebook-menu > summary")
                    await nb_menu_summary.click()
                    assert await page.locator(
                        "#chat-notebook-menu [data-nb-action='source']"
                    ).first.is_visible()
                    await page.keyboard.press("Escape")
                    assert not await page.locator(
                        "#chat-notebook-menu [data-nb-action='source']"
                    ).first.is_visible()
                    assert (
                        await page.evaluate(
                            "document.activeElement && document.activeElement.tagName === 'SUMMARY' && document.activeElement.closest('#chat-notebook-menu') !== null"
                        )
                        is True
                    )

                    await nb_menu_summary.click()
                    await page.locator(
                        "#chat-notebook-menu [data-nb-action='source']"
                    ).first.click()
                    await page.wait_for_selector(
                        "#notebooks-panel .alert-success", timeout=5000
                    )
                    await page.wait_for_selector(
                        "text=Chat: Standalone Spec Chat", timeout=5000
                    )

                    await page.goto(
                        f"{base_url}/ui/?tab=chat&conversation_id={nb_conv.id}",
                        wait_until="networkidle",
                    )
                    await page.locator("#chat-notebook-menu > summary").click()
                    await page.locator(
                        "#chat-notebook-menu [data-nb-action='attach']"
                    ).first.click()
                    await page.wait_for_selector(
                        "#sidebar-notebook-chats-menu", timeout=5000
                    )
                    assert await page.locator("#notebook-chat-select").count() == 0
                    assert "tab=notebooks&notebook_id=" in page.url
                    assert f"conversation_id={nb_conv.id}" in page.url

                    await page.click("#notebook-new-chat-btn")
                    await page.wait_for_selector(
                        "#sidebar-notebook-chats-menu .sidebar-notebook-chat-item:nth-child(2)",
                        timeout=5000,
                    )
                    assert (
                        await page.locator(
                            "#sidebar-notebook-chats-menu .sidebar-notebook-chat-item"
                        ).count()
                        >= 2
                    )

                    # Switch back to moved conversation via sidebar notebook Chats submenu
                    await page.click(
                        "#sidebar-notebook-chats-menu .sidebar-notebook-chat-link:has-text('Standalone Spec Chat')"
                    )
                    await page.wait_for_selector(
                        "text=Target wake latency is under 15 seconds.",
                        timeout=5000,
                    )
                    assert f"conversation_id={nb_conv.id}" in page.url

                    # Create a temporary chat, rename it in sidebar submenu, and delete it via #notebook-chat-actions-menu -> #notebook-delete-chat-btn
                    await page.click("#notebook-new-chat-btn")
                    await page.wait_for_selector(
                        "#sidebar-notebook-chats-menu .sidebar-notebook-chat-item:nth-child(3)",
                        timeout=5000,
                    )
                    count_before_del = await page.locator(
                        "#sidebar-notebook-chats-menu .sidebar-notebook-chat-item"
                    ).count()
                    await page.locator(
                        "#sidebar-notebook-chats-menu .sidebar-chat-rename"
                    ).first.click()
                    nb_chat_rename_inp = page.locator(
                        "#sidebar-notebook-chats-menu .sidebar-rename-input"
                    )
                    await nb_chat_rename_inp.fill("Temp Rename Chat")
                    await nb_chat_rename_inp.press("Enter")
                    await page.wait_for_selector(
                        "#sidebar-notebook-chats-menu .sidebar-notebook-chat-link:has-text('Temp Rename Chat')",
                        timeout=5000,
                    )
                    await page.click("#notebook-chat-actions-menu > summary")
                    page.once("dialog", lambda dialog: dialog.accept())
                    await page.click("#notebook-delete-chat-btn")
                    await page.wait_for_selector(
                        "#notebooks-panel .alert-success", timeout=5000
                    )
                    assert (
                        await page.locator(
                            "#sidebar-notebook-chats-menu .sidebar-notebook-chat-item"
                        ).count()
                        == count_before_del - 1
                    )
                    await page.click(
                        "#sidebar-notebook-chats-menu .sidebar-notebook-chat-link:has-text('Standalone Spec Chat')"
                    )
                    await page.wait_for_selector(
                        "text=Target wake latency is under 15 seconds.",
                        timeout=5000,
                    )

                    # Seed enough turns to overflow #chat-messages and verify anchored viewport layout
                    for idx in range(8):
                        await fake_db.add_chat_message(
                            nb_conv.id,
                            role="user",
                            content=f"Overflow check question {idx}: summarize grounded latency budget.",
                        )
                        await fake_db.add_chat_message(
                            nb_conv.id,
                            role="assistant",
                            content=(
                                f"Overflow check answer {idx}: cold boot under 15s; "
                                "keep prompt context concise and monitor slot processing carefully.\n\n"
                                "Second paragraph to ensure multi-line height in the thread container."
                            ),
                            model="qwen-32b",
                        )
                    await page.reload(wait_until="networkidle")
                    await page.wait_for_selector(
                        "#chat-messages .chat-turn-assistant", timeout=5000
                    )
                    await _assert_chat_viewport_anchored_helper(
                        page, label="notebook_chat"
                    )

                    # Notebook overflow menu opens, closes on Escape restoring focus, and renders cleanly on desktop & mobile
                    nb_actions_summary = page.locator(
                        "#notebook-chat-actions-menu > summary"
                    )
                    await nb_actions_summary.click()
                    assert await page.locator(
                        "#notebook-chat-actions-menu:has-text('Move chat into Notebook')"
                    ).is_visible()
                    await page.keyboard.press("Escape")
                    assert not await page.locator(
                        "#notebook-detach-chat-btn"
                    ).is_visible()
                    assert (
                        await page.evaluate(
                            "document.activeElement && document.activeElement.tagName === 'SUMMARY' && document.activeElement.closest('#notebook-chat-actions-menu') !== null"
                        )
                        is True
                    )

                    await nb_actions_summary.click()
                    overflow_nb_chats = await page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth"
                    )
                    assert not overflow_nb_chats
                    await page.set_viewport_size({"width": 390, "height": 844})
                    overflow_nb_chats_mobile = await page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth"
                    )
                    assert not overflow_nb_chats_mobile
                    await page.set_viewport_size({"width": 1280, "height": 800})
                    await page.keyboard.press("Escape")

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
                    assert unlabelled == [], (
                        f"Unlabelled interactive elements: {unlabelled}"
                    )

                    # Detach notebook chat back to standalone Chats
                    await page.click("#notebook-chat-actions-menu > summary")
                    await page.click("#notebook-detach-chat-btn")
                    await page.wait_for_selector(
                        "#chat-panel.chat-viewport", timeout=5000
                    )
                    await page.wait_for_selector(
                        "#sidebar-chats .sidebar-chat-link:has-text('Standalone Spec Chat')",
                        timeout=5000,
                    )
                    assert f"tab=chat&conversation_id={nb_conv.id}" in page.url
                    await page.wait_for_function(
                        "() => !document.querySelector('#tab-content.htmx-settling')",
                        timeout=5000,
                    )
                    await _assert_chat_viewport_anchored_helper(
                        page, label="standalone_chat"
                    )

                    # 6. Settings screen: sidebar tabs + "Ctrl+Enter sends message" defaults to checked
                    await page.click("#sidebar-settings-link")
                    await page.wait_for_selector(
                        "#settings-panel .settings-sidebar", timeout=5000
                    )
                    assert "tab=settings" in page.url
                    assert await page.locator("#setting-enter-to-send").count() == 0
                    ctrl_enter_toggle = page.locator("#setting-ctrl-enter-to-send")
                    assert await ctrl_enter_toggle.is_checked() is True
                    fast_write_toggle = page.locator("#setting-fast-write-finish")
                    assert await fast_write_toggle.is_checked() is True
                    await fast_write_toggle.uncheck()
                    assert (
                        await page.evaluate(
                            "window.localStorage.getItem('llm_proxy_fast_write_finish')"
                        )
                        == "0"
                    )
                    await fast_write_toggle.check()
                    assert (
                        await page.evaluate(
                            "window.localStorage.getItem('llm_proxy_fast_write_finish')"
                        )
                        == "1"
                    )
                    await ctrl_enter_toggle.uncheck()
                    assert (
                        await page.evaluate(
                            "window.localStorage.getItem('llm_proxy_ctrl_enter_to_send')"
                        )
                        == "0"
                    )
                    await page.click(
                        "#settings-panel .settings-tab-link:has-text('Nodes & Power')"
                    )
                    await page.wait_for_selector("#nodes-cards", timeout=5000)
                    await page.goto(
                        f"{base_url}/ui/?tab=chat", wait_until="networkidle"
                    )
                    await page.click("#sidebar-settings-link")
                    await page.wait_for_selector(
                        "#setting-ctrl-enter-to-send", timeout=5000
                    )
                    assert (
                        await page.locator("#setting-ctrl-enter-to-send").is_checked()
                        is False
                    )
                    await page.locator("#setting-ctrl-enter-to-send").check()
                    assert (
                        await page.evaluate(
                            "window.localStorage.getItem('llm_proxy_ctrl_enter_to_send')"
                        )
                        == "1"
                    )

                    assert page_errors == []
                    assert console_errors == []
                    assert asset_errors == []
                finally:
                    await browser.close()


class _GatedSseStream(httpx.AsyncByteStream):
    """Async SSE byte stream gated on thread-safe events for deterministic browser E2E tests."""

    def __init__(self, chunks: list[tuple[bytes, threading.Event | None]]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for payload, wait_ev in self._chunks:
            if wait_ev is not None:
                while not wait_ev.is_set():
                    await asyncio.sleep(0.02)
            yield payload


@pytest.mark.e2e
@respx.mock
async def test_playwright_chat_message_queue_while_streaming(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Verify Antigravity-style in-flight queue tray above chatbox: queue, edit, remove, drain, stop/clear."""
    from playwright.async_api import async_playwright

    await fake_db.upsert_instance(
        "queue-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    release_turn1 = threading.Event()
    release_turn4 = threading.Event()
    call_idx = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_GatedSseStream(
                    [
                        (
                            b'data: {"choices":[{"delta":{"content":"Turn 1 streaming..."}}]}\n\n',
                            None,
                        ),
                        (
                            b'data: {"choices":[{"delta":{"content":" done!"}}]}\n\ndata: [DONE]\n\n',
                            release_turn1,
                        ),
                    ]
                ),
            )
        if call_idx == 2:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    b'data: {"choices":[{"delta":{"content":"Turn 2 queued reply!"}}]}\n\n'
                    b"data: [DONE]\n\n"
                ),
            )
        if call_idx == 3:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    b'data: {"choices":[{"delta":{"content":"Turn 3 edited reply!"}}]}\n\n'
                    b"data: [DONE]\n\n"
                ),
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_GatedSseStream(
                [
                    (
                        b'data: {"choices":[{"delta":{"content":"Turn 4 running..."}}]}\n\n',
                        None,
                    ),
                    (
                        b'data: {"choices":[{"delta":{"content":" stopped."}}]}\n\ndata: [DONE]\n\n',
                        release_turn4,
                    ),
                ]
            ),
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=llm_handler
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
                try:
                    page = await browser.new_page(
                        viewport={"width": 1280, "height": 800}
                    )
                    page_errors: list[str] = []
                    console_errors: list[str] = []
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on(
                        "console",
                        lambda msg: (
                            console_errors.append(msg.text)
                            if msg.type == "error"
                            else None
                        ),
                    )

                    await page.goto(
                        f"{base_url}/ui/?tab=chat", wait_until="networkidle"
                    )
                    assert not await page.locator("#chat-queue-tray").is_visible()

                    # 1. Start Turn 1 and hold stream mid-flight
                    await page.fill("#chat_input", "First message")
                    await page.click("#chat-send-btn")
                    await page.wait_for_selector(
                        "text=Turn 1 streaming...", timeout=5000
                    )

                    assert await page.locator("#chat-stop-btn").is_visible()
                    assert await page.locator("#chat-send-btn").is_visible()
                    assert not await page.locator("#chat-send-btn").is_disabled()
                    assert "is-queuing" in (
                        await page.locator("#chat-send-btn").get_attribute("class")
                        or ""
                    )

                    # 2. Queue follow-ups while Turn 1 is streaming
                    await page.fill("#chat_input", "Second queued follow-up")
                    await page.press("#chat_input", "Enter")
                    await page.wait_for_selector(
                        "#chat-queue-tray:not([hidden])", timeout=5000
                    )
                    assert (
                        await page.locator("#chat-queue-count").text_content()
                        == "Queued (1)"
                    )
                    assert await page.locator("#chat_input").input_value() == ""

                    tray_box = await page.locator("#chat-queue-tray").bounding_box()
                    pill_box = await page.locator(".chat-composer-pill").bounding_box()
                    assert tray_box is not None and pill_box is not None
                    assert tray_box["y"] + tray_box["height"] <= pill_box["y"] + 2

                    await page.fill("#chat_input", "Third to remove")
                    await page.click("#chat-send-btn")
                    assert (
                        await page.locator("#chat-queue-count").text_content()
                        == "Queued (2)"
                    )

                    await page.fill("#chat_input", "Fourth to edit")
                    await page.press("#chat_input", "Enter")
                    assert (
                        await page.locator("#chat-queue-count").text_content()
                        == "Queued (3)"
                    )

                    # Remove & edit controls
                    await (
                        page.locator(
                            "#chat-queue-list .chat-queue-item",
                            has_text="Third to remove",
                        )
                        .locator(".chat-queue-remove-btn")
                        .click()
                    )
                    assert (
                        await page.locator("#chat-queue-count").text_content()
                        == "Queued (2)"
                    )
                    assert (
                        await page.locator(
                            "#chat-queue-list .chat-queue-item",
                            has_text="Third to remove",
                        ).count()
                        == 0
                    )

                    await (
                        page.locator(
                            "#chat-queue-list .chat-queue-item",
                            has_text="Fourth to edit",
                        )
                        .locator(".chat-queue-edit-btn")
                        .click()
                    )
                    assert (
                        await page.locator("#chat-queue-count").text_content()
                        == "Queued (1)"
                    )
                    assert (
                        await page.locator("#chat_input").input_value()
                        == "Fourth to edit"
                    )
                    await page.fill("#chat_input", "Fourth edited")
                    await page.press("#chat_input", "Enter")
                    assert (
                        await page.locator("#chat-queue-count").text_content()
                        == "Queued (2)"
                    )

                    # Mobile viewport layout check while queue tray is open
                    await page.set_viewport_size({"width": 390, "height": 844})
                    assert not await page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth"
                    )
                    m_tray = await page.locator("#chat-queue-tray").bounding_box()
                    m_pill = await page.locator(".chat-composer-pill").bounding_box()
                    assert m_tray is not None and m_pill is not None
                    assert m_tray["x"] + m_tray["width"] <= 390.5
                    assert m_tray["y"] + m_tray["height"] <= m_pill["y"] + 2
                    await page.set_viewport_size({"width": 1280, "height": 800})

                    # 3. Release Turn 1 -> Turn 2 & Turn 3 auto-drain in FIFO order
                    release_turn1.set()
                    await page.wait_for_selector(
                        "text=Turn 1 streaming... done!", timeout=5000
                    )
                    await page.wait_for_selector(
                        "text=Turn 2 queued reply!", timeout=5000
                    )
                    await page.wait_for_selector(
                        "text=Turn 3 edited reply!", timeout=5000
                    )
                    await page.wait_for_function(
                        "() => { const t = document.getElementById('chat-queue-tray'); return Boolean(t && t.hidden); }",
                        timeout=5000,
                    )

                    user_bubbles = await page.locator(
                        "#chat-messages .chat-user-bubble"
                    ).all_inner_texts()
                    assert user_bubbles[:3] == [
                        "First message",
                        "Second queued follow-up",
                        "Fourth edited",
                    ]

                    # 4. Clicking Stop keeps queued item preserved & allows Clear all
                    await page.fill("#chat_input", "Stop test message")
                    await page.click("#chat-send-btn")
                    await page.wait_for_selector("text=Turn 4 running...", timeout=5000)
                    await page.fill("#chat_input", "Preserved after stop")
                    await page.press("#chat_input", "Enter")
                    assert (
                        await page.locator("#chat-queue-count").text_content()
                        == "Queued (1)"
                    )

                    await page.click("#chat-stop-btn")
                    release_turn4.set()
                    await page.wait_for_selector(
                        "#chat-status:has-text('Stopped')", timeout=5000
                    )
                    assert await page.locator("#chat-queue-tray").is_visible()
                    assert (
                        await page.locator(
                            "#chat-queue-list .chat-queue-item",
                            has_text="Preserved after stop",
                        ).count()
                        == 1
                    )
                    assert await page.locator("#chat-queue-send-next").is_visible()

                    await page.click("#chat-queue-clear")
                    assert not await page.locator("#chat-queue-tray").is_visible()

                    assert page_errors == []
                    assert console_errors == []
                finally:
                    release_turn1.set()
                    release_turn4.set()
                    await browser.close()


@pytest.mark.e2e
@respx.mock
async def test_playwright_chat_scroll_locks_when_user_scrolls_up_during_streaming(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Scrolling up during streaming locks scrollTop while new tokens continue rendering."""
    import json

    from playwright.async_api import async_playwright

    await fake_db.upsert_instance(
        "scroll-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    release_more = threading.Event()
    long_part1 = "\\n\\n".join(
        f"Paragraph {i}: " + ("word " * 25) for i in range(1, 22)
    )
    long_part2 = "\\n\\n" + "\\n\\n".join(
        f"Tail {i}: " + ("more " * 20) for i in range(1, 8)
    )

    def llm_handler(request: httpx.Request) -> httpx.Response:
        c1 = json.dumps({"choices": [{"delta": {"content": long_part1}}]})
        c2 = json.dumps(
            {"choices": [{"delta": {"content": long_part2}, "finish_reason": "stop"}]}
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_GatedSseStream(
                [
                    (f"data: {c1}\n\n".encode(), None),
                    (f"data: {c2}\n\ndata: [DONE]\n\n".encode(), release_more),
                ]
            ),
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=llm_handler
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
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page(viewport={"width": 1280, "height": 720})
                page_errors: list[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                try:
                    await page.goto(
                        f"{base_url}/ui/?tab=chat", wait_until="networkidle"
                    )
                    await page.fill("#chat_input", "Write a long response")
                    await page.click("#chat-send-btn")
                    await page.wait_for_selector("text=Paragraph 21:", timeout=5000)

                    # Scroll up into the middle of the message
                    locked_top = await page.evaluate(
                        """() => {
                            const el = document.getElementById('chat-messages');
                            const target = Math.max(40, Math.floor(el.scrollTop / 2));
                            el.scrollTop = target;
                            el.dispatchEvent(new Event('scroll'));
                            return el.scrollTop;
                        }"""
                    )
                    assert locked_top > 0

                    # Release the rest of the stream and verify text updates while scrollTop stays locked
                    release_more.set()
                    await page.wait_for_selector("text=Tail 7:", timeout=5000)
                    await page.wait_for_selector(
                        "#chat-status:has-text('Ready')", timeout=5000
                    )
                    final_top = await page.evaluate(
                        "() => document.getElementById('chat-messages').scrollTop"
                    )
                    assert abs(final_top - locked_top) <= 2
                    assert page_errors == []
                finally:
                    release_more.set()
                    await browser.close()


@pytest.mark.e2e
async def test_playwright_notebook_monaco_workbench_tabs_splitters_and_chat(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Chromium E2E: 3-pane Monaco workbench, multi-tab state, Ctrl+S save, splitter, and chat."""
    from playwright.async_api import async_playwright

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Monaco Workbench"))
    src1 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="alpha.md",
            content="# Alpha\n\nInitial alpha text.",
            source_type="markdown",
        ),
    )
    src2 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="beta.txt",
            content="def greet():\n    return 'hello'\n",
            source_type="text",
        ),
    )
    await fake_db.upsert_instance(
        "e2e-nb-llama",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.180:8080",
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
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 900}
                )
                page = await context.new_page()
                console_errors: list[str] = []
                page_errors: list[str] = []
                page.on(
                    "console",
                    lambda msg: (
                        console_errors.append(msg.text) if msg.type == "error" else None
                    ),
                )
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))

                try:
                    await page.goto(
                        f"{base_url}/ui/?tab=notebooks&notebook_id={nb.id}&view=sources",
                        wait_until="networkidle",
                    )

                    # Open two source tabs in Monaco (auto-collapses global app sidebar on desktop)
                    await page.click(f'[data-open-source="{src1.id}"]')
                    await page.wait_for_selector(
                        f'#notebook-editor-tabs [data-tab-source-id="{src1.id}"]',
                        timeout=10000,
                    )
                    has_collapsed = await page.evaluate(
                        "() => document.body.classList.contains('sidebar-collapsed')"
                    )
                    assert has_collapsed is True
                    await page.wait_for_function(
                        "() => Boolean(window.monaco && window.monaco.editor && window.monaco.editor.getEditors().length > 0)",
                        timeout=10000,
                    )

                    await page.click(f'[data-open-source="{src2.id}"]')
                    await page.wait_for_selector(
                        f'#notebook-editor-tabs [data-tab-source-id="{src2.id}"]',
                        timeout=10000,
                    )

                    # Switch back to alpha.md, edit via Monaco model, switch to beta.py and back (dirty preserved)
                    await page.click(
                        f'#notebook-editor-tabs [data-tab-source-id="{src1.id}"]'
                    )
                    await page.evaluate(
                        """() => {
                            const ed = window.monaco.editor.getEditors()[0];
                            ed.getModel().setValue('# Alpha\\n\\nEdited in Monaco.');
                        }"""
                    )
                    await page.wait_for_selector(
                        f'#notebook-editor-tabs [data-tab-source-id="{src1.id}"].dirty',
                        timeout=3000,
                    )
                    await page.click(
                        f'#notebook-editor-tabs [data-tab-source-id="{src2.id}"]'
                    )
                    await page.click(
                        f'#notebook-editor-tabs [data-tab-source-id="{src1.id}"]'
                    )
                    val_back = await page.evaluate(
                        "() => window.monaco.editor.getEditors()[0].getValue()"
                    )
                    assert "Edited in Monaco." in val_back

                    # Save via Save button and verify persistence in fake_db
                    await page.click("#notebook-editor-save-btn")
                    await page.wait_for_function(
                        f"() => !document.querySelector('#notebook-editor-tabs [data-tab-source-id=\"{src1.id}\"]').classList.contains('dirty')",
                        timeout=5000,
                    )
                    saved_src = await fake_db.get_notebook_source(nb.id, src1.id)
                    assert saved_src is not None
                    assert "Edited in Monaco." in saved_src.content

                    # Splitter keyboard resize changes explorer width
                    before_w = await page.evaluate(
                        "() => document.getElementById('notebook-right-sidebar').getBoundingClientRect().width"
                    )
                    await page.focus("#notebook-splitter-explorer")
                    await page.keyboard.press("ArrowRight")
                    await page.keyboard.press("ArrowRight")
                    after_w = await page.evaluate(
                        "() => document.getElementById('notebook-right-sidebar').getBoundingClientRect().width"
                    )
                    assert after_w > before_w

                    # active_source_id hidden input tracks active tab
                    active_val = await page.input_value("#chat_active_source_id")
                    assert active_val == str(src1.id)

                    # Zero CSP/worker/runtime JS errors
                    assert page_errors == []
                    assert console_errors == []
                finally:
                    await browser.close()


@pytest.mark.e2e
async def test_playwright_notebook_collapsible_tree_inline_diff_and_piecemeal_commit(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Chromium E2E: collapsible Sources/Notes tree, inline diff, and piecemeal hunk commit."""
    from playwright.async_api import async_playwright

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Piecemeal NB"))
    initial_lines = [
        "# Section 1",
        "Line 2 unchanged",
        "Line 3 unchanged",
        "Line 4 unchanged",
        "Line 5 unchanged",
        "Line 6 unchanged",
        "Line 7 unchanged",
        "Line 8 unchanged",
        "# Section 2",
        "Line 10 unchanged",
    ]
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="chapters.md",
            content="\n".join(initial_lines),
            source_type="markdown",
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
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 900}
                )
                page = await context.new_page()
                page_errors: list[str] = []
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                try:
                    await page.goto(
                        f"{base_url}/ui/?tab=notebooks&notebook_id={nb.id}&view=sources",
                        wait_until="networkidle",
                    )

                    # Collapsible Sources and Notes tree groups exist in Explorer
                    await page.wait_for_selector(
                        "details.notebook-tree-group summary:has-text('Sources (1)')"
                    )
                    await page.wait_for_selector(
                        "details.notebook-tree-group summary:has-text('Notes (0)')"
                    )

                    # Open source in middle Monaco editor
                    await page.click(f'[data-open-source="{src.id}"]')
                    await page.wait_for_function(
                        "() => Boolean(window.monaco && window.monaco.editor && window.monaco.editor.getEditors().length > 0)",
                        timeout=10000,
                    )

                    # Edit two separated hunks (line 1 and line 10)
                    await page.evaluate(
                        """() => {
                            const ed = window.monaco.editor.getEditors()[0];
                            const lines = ed.getValue().split('\\n');
                            lines[0] = '# Section 1 (Edited)';
                            lines[9] = 'Line 10 edited';
                            ed.getModel().setValue(lines.join('\\n'));
                        }"""
                    )

                    # Toggle Inline Diff and wait for piecemeal hunk commit buttons
                    await page.click("#notebook-editor-diff-btn")
                    await page.wait_for_selector(
                        '#notebook-editor-hunks-bar [data-commit-hunk="0"]',
                        timeout=5000,
                    )
                    await page.wait_for_selector(
                        '#notebook-editor-hunks-bar [data-commit-hunk="1"]',
                        timeout=5000,
                    )

                    # Commit ONLY Hunk 1 (index 0)
                    await page.click(
                        '#notebook-editor-hunks-bar [data-commit-hunk="0"]'
                    )
                    await page.wait_for_function(
                        "() => document.querySelectorAll('#notebook-editor-hunks-bar [data-commit-hunk]').length === 1",
                        timeout=5000,
                    )

                    mid_src = await fake_db.get_notebook_source(nb.id, src.id)
                    assert mid_src is not None
                    assert "# Section 1 (Edited)" in mid_src.content
                    assert "Line 10 edited" not in mid_src.content
                    assert "Line 10 unchanged" in mid_src.content

                    # Tab remains dirty with Hunk 2 still uncommitted; Commit All persists Hunk 2
                    await page.click("#notebook-editor-save-btn")
                    await page.wait_for_function(
                        f"() => !document.querySelector('#notebook-editor-tabs [data-tab-source-id=\"{src.id}\"]').classList.contains('dirty')",
                        timeout=5000,
                    )
                    final_src = await fake_db.get_notebook_source(nb.id, src.id)
                    assert final_src is not None
                    assert "# Section 1 (Edited)" in final_src.content
                    assert "Line 10 edited" in final_src.content
                    assert page_errors == []
                finally:
                    await browser.close()


@pytest.mark.e2e
async def test_playwright_workspace_ide_terminal_and_auto_file_sync(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    tmp_path: Any,
) -> None:
    """Verify real browser IDE Terminal auto-connects, executes commands, strips ANSI, and auto-syncs file changes."""
    playwright_async = pytest.importorskip("playwright.async_api")
    async_playwright = playwright_async.async_playwright

    ws_dir = tmp_path / "e2e_ws"
    ws_dir.mkdir()
    (ws_dir / "initial.py").write_text("print('init')\n", encoding="utf-8")

    ws = await fake_db.create_workspace(name="e2e-proj", root_path=str(ws_dir))
    ui_settings = test_settings.model_copy(
        update={"ui_require_auth": False, "agent_workspace_root": str(tmp_path)}
    )

    async with httpx.AsyncClient() as client:
        with _running_isolated_server(
            settings=ui_settings,
            db=fake_db,
            pm=fake_power_manager,
            batch_enqueue=fake_batch_enqueue,
            http_client=client,
        ) as base_url:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                try:
                    page = await browser.new_page(viewport={"width": 1280, "height": 860})
                    page_errors: list[str] = []
                    page.on("pageerror", lambda err: page_errors.append(str(err)))

                    await page.goto(
                        f"{base_url}/ui/?tab=workspace&workspace_id={ws.id}",
                        wait_until="networkidle",
                    )

                    # 1. Terminal auto-connects without clicking the topbar Terminal button
                    await page.wait_for_function(
                        "() => (document.getElementById('workspace-drawer-output')?.textContent || '').includes('Connected to sandboxed PTY.')",
                        timeout=8000,
                    )

                    # 1b. Workspace Agent composer enables web tools and Build/Plan/Ask mode selector
                    assert (
                        await page.locator(
                            "#chat-form input[name='builtin_tools'][value='web']"
                        ).count()
                        == 1
                    )
                    assert await page.locator("#workspace-agent-mode").input_value() == "build"

                    # 2. Typing directly in the unified terminal window runs the command cleanly
                    await page.click("#workspace-drawer-output")
                    assert await page.locator("#workspace-drawer-output .workspace-terminal-cursor").count() == 1
                    await page.keyboard.type("echo e2e_terminal_ok")
                    await page.keyboard.press("Enter")
                    await page.wait_for_function(
                        "() => (document.getElementById('workspace-drawer-output')?.textContent || '').includes('e2e_terminal_ok')",
                        timeout=8000,
                    )
                    term_text = await page.locator("#workspace-drawer-output").text_content() or ""
                    assert "\x1b[" not in term_text

                    # 3. Creating a file on disk auto-updates Explorer without clicking Refresh
                    (ws_dir / "e2e_created.txt").write_text("hello\n", encoding="utf-8")
                    await page.wait_for_function(
                        "() => (document.getElementById('workspace-file-tree')?.textContent || '').includes('e2e_created.txt')",
                        timeout=8000,
                    )

                    # 3b. Sending a chat message in Workspace IDE keeps tab=workspace&workspace_id=... in URL across refresh
                    await page.fill("#chat_input", "hello workspace")
                    await page.click("#chat-send-btn")
                    await page.wait_for_function(
                        "() => window.location.search.includes('conversation_id=')",
                        timeout=5000,
                    )
                    assert "tab=workspace" in page.url
                    assert f"workspace_id={ws.id}" in page.url
                    await page.reload(wait_until="networkidle")
                    await page.wait_for_selector("#workspace-agent-pane", timeout=5000)

                    # 4. Settings -> IDE includes editor settings + Command Whitelist (with inline Edit)
                    await page.click("#sidebar-settings-link")
                    await page.wait_for_selector("#settings-panel", timeout=5000)
                    await page.click("#settings-panel .settings-tab-link:has-text('IDE')")
                    await page.wait_for_selector("#settings-ide-panel", timeout=5000)
                    await page.wait_for_selector("#settings-whitelist-panel", timeout=5000)
                    assert not await page.locator("#settings-whitelist-error").is_visible()

                    await page.fill("#settings-whitelist-input", "pytest")
                    await page.click("#settings-whitelist-form button[type='submit']")
                    await page.wait_for_selector(
                        "#settings-whitelist-list .workspace-whitelist-chip code:has-text('pytest')",
                        timeout=5000,
                    )
                    await page.click("#settings-whitelist-list .workspace-whitelist-edit")
                    await page.fill("#settings-whitelist-list .workspace-whitelist-edit-input", "pytest -q")
                    await page.click("#settings-whitelist-list button:has-text('Save')")
                    await page.wait_for_selector(
                        "#settings-whitelist-list .workspace-whitelist-chip code:has-text('pytest -q')",
                        timeout=5000,
                    )

                    assert page_errors == []
                finally:
                    await browser.close()

"""Stealth Camoufox browser sandbox FastAPI sidecar (S4B.2–S4B.9).

Runs isolated from workspace files and host secrets, uses ``Camoufox(headless="virtual",
humanize=True)`` (mirroring story_bot), enforces SSRF/DNS-rebinding ``page.route`` checks,
blocks file downloads, and reports CAPTCHA gates as ``blocked_captcha`` without bypassing.
"""

from __future__ import annotations

import base64
import os
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from llm_proxy.browser_sandbox.security import (
    detect_captcha_challenge,
    sanitize_extracted_text,
    validate_browser_url,
)
from llm_proxy.sidecar_auth import SidecarAuthMiddleware


class BrowserExtractRequest(BaseModel):
    url: str
    include_screenshot: bool = False
    wait_ms: int = Field(default=1000, ge=0, le=10000)


class BrowserExtractResponse(BaseModel):
    status: str  # "ok" | "blocked_captcha" | "blocked_ssrf"
    url: str
    title: str = ""
    text: str = ""
    screenshot_data_uri: str | None = None
    message: str = ""


def _parse_preview_origins() -> frozenset[str]:
    raw = os.environ.get("BROWSER_ALLOWED_PREVIEW_ORIGINS", "")
    return frozenset(o.strip().rstrip("/") for o in raw.split(",") if o.strip())


def create_browser_sandbox_app(*, auth_secret: str) -> FastAPI:
    """Create the HMAC-authenticated Camoufox browser sandbox FastAPI app."""
    app = FastAPI(title="llm-proxy-browser-sandbox", docs_url=None, redoc_url=None)
    app.add_middleware(SidecarAuthMiddleware, secret=auth_secret)
    allowed_previews = _parse_preview_origins()

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "engine": "camoufox"}

    @app.post("/v1/extract", response_model=BrowserExtractResponse)
    async def extract_page(req: BrowserExtractRequest) -> BrowserExtractResponse:
        ok, reason = validate_browser_url(
            req.url, resolve_dns=True, allowed_preview_origins=allowed_previews
        )
        if not ok:
            return BrowserExtractResponse(
                status="blocked_ssrf", url=req.url, message=reason
            )

        try:
            from camoufox.async_api import AsyncCamoufox  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover
            raise HTTPException(
                status_code=503, detail="Camoufox is not installed in this environment."
            ) from exc

        async with AsyncCamoufox(headless="virtual", humanize=True) as browser:  # pragma: no cover
            context = await browser.new_context(accept_downloads=False)
            page = await context.new_page()

            async def _route_guard(route: Any) -> None:
                r_ok, _ = validate_browser_url(
                    route.request.url,
                    resolve_dns=True,
                    allowed_preview_origins=allowed_previews,
                )
                if not r_ok:
                    await route.abort("blockedbyclient")
                else:
                    await route.continue_()

            await page.route("**/*", _route_guard)
            await page.goto(req.url, wait_until="domcontentloaded", timeout=30_000)
            if req.wait_ms > 0:
                await page.wait_for_timeout(req.wait_ms)

            title = await page.title()
            html = await page.content()
            if detect_captcha_challenge(title=title, html=html):
                return BrowserExtractResponse(
                    status="blocked_captcha",
                    url=page.url,
                    title=title,
                    message="Target page is gated by a CAPTCHA or anti-bot challenge; stopping without bypass.",
                )

            raw_text = await page.evaluate("() => document.body ? document.body.innerText : ''")
            clean_text = sanitize_extracted_text(str(raw_text or ""))
            shot_uri: str | None = None
            if req.include_screenshot:
                png_bytes = await page.screenshot(type="png", full_page=False)
                shot_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")

            return BrowserExtractResponse(
                status="ok",
                url=page.url,
                title=sanitize_extracted_text(title, max_chars=500),
                text=clean_text,
                screenshot_data_uri=shot_uri,
            )

    return app


def _create_default_app() -> FastAPI:  # pragma: no cover
    secret = os.environ.get("BROWSER_SANDBOX_AUTH_SECRET", "")
    return create_browser_sandbox_app(auth_secret=secret)

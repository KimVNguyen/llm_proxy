"""Authenticated async HTTP client for the stealth Camoufox browser sandbox (S4B)."""

from __future__ import annotations

import json
from typing import Any

import httpx

from llm_proxy.sidecar_auth import sign_sidecar_headers


class BrowserSandboxClient:
    """Async HMAC-signed client for ``browser-sandbox``."""

    def __init__(
        self,
        *,
        base_url: str,
        auth_secret: str,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 45.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._auth_secret = auth_secret
        self._owns_client = http_client is None
        self._client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=5.0))
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def extract(
        self, url: str, *, include_screenshot: bool = False, wait_ms: int = 1000
    ) -> dict[str, Any]:
        """Navigate and extract sanitized text (+ optional screenshot) from ``url``."""
        path = "/v1/extract"
        payload = {
            "url": url,
            "include_screenshot": include_screenshot,
            "wait_ms": wait_ms,
        }
        body = json.dumps(payload).encode("utf-8")
        headers = sign_sidecar_headers(
            secret=self._auth_secret, method="POST", path=path, body=body
        )
        headers["Content-Type"] = "application/json"
        resp = await self._client.post(
            f"{self._base_url}{path}", content=body, headers=headers
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

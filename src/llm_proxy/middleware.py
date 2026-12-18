"""Pure-ASGI middleware: security headers, request-size limits, and rate limiting."""

import json
import time
from collections.abc import Callable
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "worker-src 'self' blob:; "
    "connect-src 'self' ws: wss:; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
_CSP_EXEMPT_PATHS = frozenset({"/docs", "/redoc", "/docs/oauth2-redirect"})
_STATIC_HEADERS = {
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}


class SecurityHeadersMiddleware:
    """Add clickjacking, MIME-sniffing, referrer, and CSP headers to every response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path", ""))

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for key, value in _STATIC_HEADERS.items():
                    if key not in headers:
                        headers[key] = value
                if (
                    path not in _CSP_EXEMPT_PATHS
                    and "content-security-policy" not in headers
                ):
                    headers["content-security-policy"] = CONTENT_SECURITY_POLICY
            await send(message)

        await self.app(scope, receive, send_wrapper)


async def _send_json(
    send: Send, status: int, body: dict[str, Any], extra: dict[str, str]
) -> None:
    payload = json.dumps(body).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode("ascii")),
    ]
    headers.extend((k.encode("latin-1"), v.encode("latin-1")) for k, v in extra.items())
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})


class _BodyTooLargeError(Exception):
    pass


class BodySizeLimitMiddleware:
    """Reject request bodies above a per-surface byte limit (413), even when chunked."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        api_limit: int,
        ui_limit: int,
        ui_prefix: str,
        default_limit: int = 64 * 1024,
    ) -> None:
        self.app = app
        self.api_limit = api_limit
        self.ui_limit = ui_limit
        self.ui_prefix = ui_prefix.rstrip("/")
        self.default_limit = default_limit

    def _limit_for(self, path: str) -> int:
        if path.startswith(("/v1/", "/api/")) or path in {"/v1", "/api"}:
            return self.api_limit
        if path == self.ui_prefix or path.startswith(self.ui_prefix + "/"):
            return self.ui_limit
        return self.default_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limit_for(str(scope.get("path", "")))
        declared = dict(scope.get("headers", [])).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await self._reject(send, limit)
            return

        received = 0
        response_started = False

        async def receive_wrapper() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLargeError
            return message

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        except _BodyTooLargeError:
            if response_started:
                raise
            await self._reject(send, limit)

    @staticmethod
    async def _reject(send: Send, limit: int) -> None:
        await _send_json(
            send,
            413,
            {
                "error": {
                    "message": f"Request body exceeds {limit} bytes",
                    "type": "invalid_request_error",
                }
            },
            {"connection": "close"},
        )


class RateLimitMiddleware:
    """Per-client token-bucket limiter for the API surface and mutating UI requests."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        api_per_minute: int,
        ui_per_minute: int,
        ui_prefix: str,
        clock: Callable[[], float] = time.monotonic,
        max_tracked_clients: int = 4096,
    ) -> None:
        self.app = app
        self.api_per_minute = api_per_minute
        self.ui_per_minute = ui_per_minute
        self.ui_prefix = ui_prefix.rstrip("/")
        self.clock = clock
        self.max_tracked_clients = max_tracked_clients
        self._buckets: dict[tuple[str, str], tuple[float, float]] = {}

    def _bucket_for(self, scope: Scope) -> tuple[str, int] | None:
        path = str(scope.get("path", ""))
        if path.startswith(("/v1/", "/api/")) or path in {"/v1", "/api"}:
            return ("api", self.api_per_minute)
        in_ui = path == self.ui_prefix or path.startswith(self.ui_prefix + "/")
        if (
            in_ui
            and not path.startswith(self.ui_prefix + "/static/")
            and scope.get("method", "GET").upper() not in {"GET", "HEAD", "OPTIONS"}
        ):
            return ("ui", self.ui_per_minute)
        return None

    def _consume(self, name: str, client: str, per_minute: int) -> float:
        """Return 0.0 when allowed, otherwise seconds to wait before retrying."""
        now = self.clock()
        capacity = float(max(10, per_minute // 4))
        rate = per_minute / 60.0
        key = (name, client)
        tokens, last = self._buckets.get(key, (capacity, now))
        tokens = min(capacity, tokens + (now - last) * rate)
        if tokens >= 1.0:
            self._buckets[key] = (tokens - 1.0, now)
            if len(self._buckets) > self.max_tracked_clients:
                self._prune(now)
            return 0.0
        self._buckets[key] = (tokens, now)
        return (1.0 - tokens) / rate

    def _prune(self, now: float) -> None:
        stale = [
            key for key, (_tokens, last) in self._buckets.items() if now - last > 300.0
        ]
        for key in stale:
            del self._buckets[key]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        bucket = self._bucket_for(scope)
        if bucket is not None and bucket[1] > 0:
            client = scope.get("client")
            client_host = str(client[0]) if client else "unknown"
            wait = self._consume(bucket[0], client_host, bucket[1])
            if wait > 0.0:
                retry_after = str(max(1, int(wait) + 1))
                await _send_json(
                    send,
                    429,
                    {
                        "error": {
                            "message": "Rate limit exceeded",
                            "type": "rate_limit_error",
                        }
                    },
                    {"retry-after": retry_after},
                )
                return
        await self.app(scope, receive, send)

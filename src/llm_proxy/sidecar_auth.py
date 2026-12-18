"""Shared HMAC-SHA256 request signing and verification for sidecar services (S2.2).

Used by both ``sandbox`` and ``browser-sandbox`` daemons and their HTTP clients to prevent
unauthorized local/container access and replay attacks without duplicating auth logic.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Mapping

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

HEADER_TIMESTAMP = "X-Sidecar-Timestamp"
HEADER_SIGNATURE = "X-Sidecar-Signature"
DEFAULT_MAX_SKEW_SECONDS = 60


def _canonical_message(
    *, method: str, path: str, timestamp: int, body: bytes
) -> bytes:
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{method.upper()}\n{path}\n{timestamp}\n{body_hash}".encode()


def sign_sidecar_headers(
    *,
    secret: str,
    method: str,
    path: str,
    body: bytes = b"",
    timestamp: int | None = None,
) -> dict[str, str]:
    """Compute HMAC-SHA256 authentication headers for a sidecar HTTP request."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    msg = _canonical_message(method=method, path=path, timestamp=ts, body=body)
    sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return {
        HEADER_TIMESTAMP: str(ts),
        HEADER_SIGNATURE: sig,
    }


def verify_sidecar_signature(
    *,
    secret: str,
    method: str,
    path: str,
    body: bytes,
    headers: Mapping[str, str],
    now: int | None = None,
    max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
) -> tuple[bool, str]:
    """Verify HMAC-SHA256 signature and timestamp replay window in constant time."""
    if not secret:
        return False, "sidecar auth secret not configured"
    # Case-insensitive header lookup.
    lower_headers = {k.lower(): v for k, v in headers.items()}
    raw_ts = lower_headers.get(HEADER_TIMESTAMP.lower(), "").strip()
    raw_sig = lower_headers.get(HEADER_SIGNATURE.lower(), "").strip()
    if not raw_ts or not raw_sig:
        return False, "missing auth headers"
    try:
        ts = int(raw_ts)
    except ValueError:
        return False, "invalid timestamp"

    current = int(time.time()) if now is None else int(now)
    if abs(current - ts) > max_skew_seconds:
        return False, "expired timestamp"

    msg = _canonical_message(method=method, path=path, timestamp=ts, body=body)
    expected = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, raw_sig):
        return False, "invalid signature"
    return True, "ok"


class SidecarAuthMiddleware(BaseHTTPMiddleware):
    """FastAPI/Starlette middleware enforcing HMAC-SHA256 auth on sidecar routes."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        secret: str,
        exempt_paths: frozenset[str] = frozenset({"/healthz", "/readyz"}),
        max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
    ) -> None:
        super().__init__(app)
        self._secret = secret
        self._exempt_paths = exempt_paths
        self._max_skew_seconds = max_skew_seconds

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if request.url.path in self._exempt_paths:
            return await call_next(request)
        body = await request.body()
        ok, reason = verify_sidecar_signature(
            secret=self._secret,
            method=request.method,
            path=request.url.path,
            body=body,
            headers=request.headers,
            max_skew_seconds=self._max_skew_seconds,
        )
        if not ok:
            return JSONResponse(
                status_code=401,
                content={"error": {"message": f"Unauthorized: {reason}"}},
            )
        return await call_next(request)

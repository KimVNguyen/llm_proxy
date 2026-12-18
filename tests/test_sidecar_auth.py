"""Unit tests for shared HMAC-SHA256 sidecar authentication (S2.2)."""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_proxy.sidecar_auth import (
    SidecarAuthMiddleware,
    sign_sidecar_headers,
    verify_sidecar_signature,
)


def test_sign_and_verify_sidecar_headers_roundtrip() -> None:
    """S2.2: Valid HMAC signature passes verification within the replay window."""
    secret = "test-super-secret-key-0123456789"
    body = b'{"path": "README.md"}'
    now = int(time.time())
    headers = sign_sidecar_headers(
        secret=secret,
        method="POST",
        path="/v1/files/read",
        body=body,
        timestamp=now,
    )
    ok, reason = verify_sidecar_signature(
        secret=secret,
        method="POST",
        path="/v1/files/read",
        body=body,
        headers=headers,
        now=now + 5,
    )
    assert ok is True
    assert reason == "ok"


@pytest.mark.parametrize(
    ("mutate_kw", "expected_reason"),
    [
        ({"body": b'{"path": "tampered"}'}, "invalid signature"),
        ({"path": "/v1/files/write"}, "invalid signature"),
        ({"now_offset": 120}, "expired timestamp"),
        ({"now_offset": -120}, "expired timestamp"),
    ],
)
def test_verify_sidecar_signature_rejects_tampering_and_replay(
    mutate_kw: dict[str, object], expected_reason: str
) -> None:
    """S2.2: Tampered body/path or expired timestamps are rejected."""
    secret = "test-super-secret-key-0123456789"
    body = b'{"path": "README.md"}'
    now = int(time.time())
    headers = sign_sidecar_headers(
        secret=secret,
        method="POST",
        path="/v1/files/read",
        body=body,
        timestamp=now,
    )
    ok, reason = verify_sidecar_signature(
        secret=secret,
        method="POST",
        path=str(mutate_kw.get("path", "/v1/files/read")),
        body=bytes(mutate_kw.get("body", body)),  # type: ignore[arg-type]
        headers=headers,
        now=now + int(mutate_kw.get("now_offset", 0)),  # type: ignore[arg-type]
    )
    assert ok is False
    assert expected_reason in reason


def test_sidecar_auth_middleware_enforces_auth_except_healthz() -> None:
    """S2.2: Middleware allows /healthz without auth and blocks unsigned API calls."""
    secret = "middleware-secret-0123456789"
    app = FastAPI()
    app.add_middleware(SidecarAuthMiddleware, secret=secret)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/ping")
    def ping() -> dict[str, str]:
        return {"pong": "yes"}

    client = TestClient(app)
    assert client.get("/healthz").status_code == 200
    assert client.post("/v1/ping", json={"a": 1}).status_code == 401

    raw = b'{"a":1}'
    hdrs = sign_sidecar_headers(secret=secret, method="POST", path="/v1/ping", body=raw)
    hdrs["Content-Type"] = "application/json"
    resp = client.post("/v1/ping", content=raw, headers=hdrs)
    assert resp.status_code == 200
    assert resp.json() == {"pong": "yes"}

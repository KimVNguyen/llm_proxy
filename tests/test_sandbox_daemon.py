"""Unit tests for the isolated sandbox daemon, PTY manager, and SandboxClient (S2.3–S2.4)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from llm_proxy.sandbox.client import SandboxCircuitOpenError, SandboxClient
from llm_proxy.sandbox.daemon import create_sandbox_app
from llm_proxy.sandbox.pty_manager import PtySessionManager


@pytest.mark.asyncio
async def test_sandbox_client_file_crud_and_confinement(tmp_path: Path) -> None:
    """S2.3/S2.4: SandboxClient performs confined read/write/patch/move/delete/list/grep."""
    secret = "sandbox-unit-secret-0123456789"
    app = create_sandbox_app(workspace_root=tmp_path, auth_secret=secret)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sandbox.local") as http:
        client = SandboxClient(
            base_url="http://sandbox.local",
            auth_secret=secret,
            http_client=http,
        )
        # Write
        w = await client.write_file("src/hello.py", "def greet():\n    return 'hi'\n")
        assert w.path == "src/hello.py"
        # Read
        r = await client.read_file("src/hello.py")
        assert "return 'hi'" in r.content
        assert r.total_lines == 2
        # Patch
        p = await client.patch_file("src/hello.py", old_text="'hi'", new_text="'hello'")
        assert p.applied is True
        # Grep
        g = await client.grep("hello")
        assert any(m.path == "src/hello.py" for m in g.matches)
        # List
        ls = await client.list_files()
        assert "src/hello.py" in ls.files
        # Move
        await client.move_file("src/hello.py", "src/greet.py")
        assert (tmp_path / "src" / "greet.py").exists()
        assert not (tmp_path / "src" / "hello.py").exists()
        # Delete
        await client.delete_file("src/greet.py")
        assert not (tmp_path / "src" / "greet.py").exists()

        # Path traversal must be rejected with 400
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client.read_file("../../etc/passwd")
        assert exc_info.value.response.status_code == 400


@pytest.mark.asyncio
async def test_sandbox_binary_and_size_guard(tmp_path: Path) -> None:
    """S2.3: Sandbox rejects binary files and files exceeding 1 MB."""
    secret = "sandbox-unit-secret-0123456789"
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01\x02\x03binary")
    (tmp_path / "huge.txt").write_bytes(b"a" * (1_048_576 + 10))
    app = create_sandbox_app(workspace_root=tmp_path, auth_secret=secret)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sandbox.local") as http:
        client = SandboxClient(
            base_url="http://sandbox.local",
            auth_secret=secret,
            http_client=http,
        )
        with pytest.raises(httpx.HTTPStatusError) as exc_bin:
            await client.read_file("bin.dat")
        assert exc_bin.value.response.status_code == 400

        with pytest.raises(httpx.HTTPStatusError) as exc_huge:
            await client.read_file("huge.txt")
        assert exc_huge.value.response.status_code == 400


@pytest.mark.asyncio
async def test_sandbox_exec_command_and_background_task(tmp_path: Path) -> None:
    """S2.3: Sandbox executes commands with timeout and manages background tasks."""
    secret = "sandbox-unit-secret-0123456789"
    app = create_sandbox_app(workspace_root=tmp_path, auth_secret=secret)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sandbox.local") as http:
        client = SandboxClient(
            base_url="http://sandbox.local",
            auth_secret=secret,
            http_client=http,
        )
        res = await client.exec_command("echo sandbox-ok")
        assert res.exit_code == 0
        assert "sandbox-ok" in res.stdout

        bg = await client.start_background_task("sleep 5")
        assert bg.running is True
        stopped = await client.stop_background_task(bg.task_id)
        assert stopped.running is False


@pytest.mark.asyncio
async def test_sandbox_client_circuit_breaker_opens_on_failures() -> None:
    """S2.4/S6.6: SandboxClient opens its circuit breaker after consecutive transport failures."""

    def _fail_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sandbox unreachable")

    transport = httpx.MockTransport(_fail_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://sandbox.local") as http:
        client = SandboxClient(
            base_url="http://sandbox.local",
            auth_secret="secret",
            http_client=http,
            circuit_failure_threshold=2,
            circuit_reset_seconds=60.0,
        )
        for _ in range(2):
            with pytest.raises(httpx.ConnectError):
                await client.list_files()
        with pytest.raises(SandboxCircuitOpenError):
            await client.list_files()


def test_pty_session_manager_enforces_max_sessions_and_cleanup(tmp_path: Path) -> None:
    """S2.4: PtySessionManager creates, writes/reads, enforces capacity, and closes cleanly."""
    mgr = PtySessionManager(workspace_root=tmp_path, max_sessions=1)
    sid = mgr.create_session()
    try:
        with pytest.raises(RuntimeError, match="Maximum PTY sessions"):
            mgr.create_session()
        mgr.write(sid, b"echo pty_works\n")
        assert sid in mgr.list_sessions()
    finally:
        mgr.close_session(sid)
    assert mgr.list_sessions() == []


def test_sandbox_rejects_unsigned_requests(tmp_path: Path) -> None:
    """S2.2/S2.3: Unsigned requests to sandbox daemon return 401."""
    from fastapi.testclient import TestClient

    app = create_sandbox_app(workspace_root=tmp_path, auth_secret="secret123")
    client = TestClient(app)
    assert client.get("/healthz").status_code == 200
    resp = client.post("/v1/files/list", content=json.dumps({}))
    assert resp.status_code == 401

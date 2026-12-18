"""Authenticated async HTTP client with circuit breaker for the sandbox sidecar (S2.4)."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from llm_proxy.sandbox.models import (
    BackgroundTaskStatusResponse,
    ExecCommandResponse,
    FilePatchResponse,
    FileReadResponse,
    FileWriteResponse,
    GrepResponse,
    ListFilesResponse,
)
from llm_proxy.sidecar_auth import sign_sidecar_headers


class SandboxCircuitOpenError(RuntimeError):
    """Raised when the sandbox circuit breaker is open after repeated connection failures."""


class SandboxClient:
    """Async HMAC-authenticated client for the isolated sandbox sidecar."""

    def __init__(
        self,
        *,
        base_url: str,
        auth_secret: str,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 125.0,
        circuit_failure_threshold: int = 3,
        circuit_reset_seconds: float = 30.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._auth_secret = auth_secret
        self._owns_client = http_client is None
        self._client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=5.0))
        )
        self._failure_threshold = max(1, circuit_failure_threshold)
        self._reset_seconds = max(1.0, circuit_reset_seconds)
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0

    async def aclose(self) -> None:
        """Close the underlying HTTP client if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    def _check_circuit(self) -> None:
        if self._circuit_open_until > 0.0:
            if time.monotonic() < self._circuit_open_until:
                raise SandboxCircuitOpenError(
                    "Sandbox sidecar temporarily unavailable (circuit breaker open)."
                )
            self._circuit_open_until = 0.0
            self._consecutive_failures = 0

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0

    def _record_transport_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._failure_threshold:
            self._circuit_open_until = time.monotonic() + self._reset_seconds

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self._check_circuit()
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        headers = sign_sidecar_headers(
            secret=self._auth_secret, method=method, path=path, body=body
        )
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            resp = await self._client.request(
                method, f"{self._base_url}{path}", content=body, headers=headers
            )
        except httpx.TransportError:
            self._record_transport_failure()
            raise
        self._record_success()
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    async def healthz(self) -> bool:
        """Return True if the sandbox daemon responds HTTP 200 on /healthz."""
        try:
            resp = await self._client.get(f"{self._base_url}/healthz", timeout=3.0)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def list_files(
        self, *, subdir: str = "", max_entries: int = 500
    ) -> ListFilesResponse:
        data = await self._request(
            "POST", "/v1/files/list", {"subdir": subdir, "max_entries": max_entries}
        )
        return ListFilesResponse.model_validate(data)

    async def read_file(
        self,
        path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> FileReadResponse:
        data = await self._request(
            "POST",
            "/v1/files/read",
            {"path": path, "start_line": start_line, "end_line": end_line},
        )
        return FileReadResponse.model_validate(data)

    async def write_file(self, path: str, content: str) -> FileWriteResponse:
        data = await self._request(
            "POST", "/v1/files/write", {"path": path, "content": content}
        )
        return FileWriteResponse.model_validate(data)

    async def patch_file(
        self,
        path: str,
        *,
        old_text: str,
        new_text: str,
        replace_all: bool = False,
    ) -> FilePatchResponse:
        data = await self._request(
            "POST",
            "/v1/files/patch",
            {
                "path": path,
                "old_text": old_text,
                "new_text": new_text,
                "replace_all": replace_all,
            },
        )
        return FilePatchResponse.model_validate(data)

    async def delete_file(self, path: str) -> None:
        await self._request("POST", "/v1/files/delete", {"path": path})

    async def move_file(self, src_path: str, dst_path: str) -> None:
        await self._request(
            "POST", "/v1/files/move", {"src_path": src_path, "dst_path": dst_path}
        )

    async def grep(
        self, pattern: str, *, subdir: str = "", max_matches: int = 100
    ) -> GrepResponse:
        data = await self._request(
            "POST",
            "/v1/files/grep",
            {"pattern": pattern, "subdir": subdir, "max_matches": max_matches},
        )
        return GrepResponse.model_validate(data)

    async def exec_command(
        self, command: str, *, cwd: str = "", timeout_seconds: float = 30.0
    ) -> ExecCommandResponse:
        data = await self._request(
            "POST",
            "/v1/exec",
            {"command": command, "cwd": cwd, "timeout_seconds": timeout_seconds},
        )
        return ExecCommandResponse.model_validate(data)

    async def start_background_task(
        self, command: str, *, cwd: str = ""
    ) -> BackgroundTaskStatusResponse:
        data = await self._request(
            "POST", "/v1/tasks/start", {"command": command, "cwd": cwd}
        )
        return BackgroundTaskStatusResponse.model_validate(data)

    async def get_background_task(self, task_id: str) -> BackgroundTaskStatusResponse:
        data = await self._request("GET", f"/v1/tasks/{task_id}")
        return BackgroundTaskStatusResponse.model_validate(data)

    async def stop_background_task(self, task_id: str) -> BackgroundTaskStatusResponse:
        data = await self._request("POST", f"/v1/tasks/{task_id}/stop", {})
        return BackgroundTaskStatusResponse.model_validate(data)

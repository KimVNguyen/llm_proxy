"""Isolated sandbox sidecar FastAPI daemon (S2.3).

Executes file CRUD, workspace search, bounded subprocess commands, and background tasks
inside a confined container with HMAC-SHA256 authentication and zero access to DB/SSH secrets.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException

from llm_proxy.sandbox.models import (
    BackgroundTaskStartRequest,
    BackgroundTaskStatusResponse,
    ExecCommandRequest,
    ExecCommandResponse,
    FileDeleteRequest,
    FileMoveRequest,
    FilePatchRequest,
    FilePatchResponse,
    FileReadRequest,
    FileReadResponse,
    FileWriteRequest,
    FileWriteResponse,
    GrepMatch,
    GrepRequest,
    GrepResponse,
    ListFilesRequest,
    ListFilesResponse,
)
from llm_proxy.sidecar_auth import SidecarAuthMiddleware

MAX_FILE_BYTES = 1_048_576  # 1 MiB text guard
MAX_EXEC_OUTPUT_BYTES = 65_536  # 64 KiB stdout/stderr cap
MAX_BACKGROUND_TASKS = 8
_SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"})


def _resolve_confined_path(root: Path, rel_path: str, *, allow_root: bool = False) -> Path:
    """Resolve ``rel_path`` strictly inside ``root``, rejecting traversal and ``.git/`` edits."""
    cleaned = rel_path.strip()
    if not cleaned:
        if allow_root:
            return root
        raise HTTPException(status_code=400, detail="Path must not be empty.")
    if Path(cleaned).is_absolute():
        raise HTTPException(status_code=400, detail="Absolute paths are not allowed.")
    candidate = (root / cleaned).resolve()
    try:
        rel = candidate.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Path escapes workspace root.") from exc
    if rel.parts and rel.parts[0] == ".git":
        raise HTTPException(status_code=400, detail="Direct access to .git internals is blocked.")
    return candidate


def _assert_text_file(path: Path) -> bytes:
    """Read raw bytes and reject missing, >1 MiB, or NUL-containing binary files."""
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found.")
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"File exceeds {MAX_FILE_BYTES} byte text limit ({size} bytes).",
        )
    raw = path.read_bytes()
    if b"\x00" in raw[:8192]:
        raise HTTPException(status_code=400, detail="Binary files are not supported.")
    return raw


def _scrubbed_env(workspace_root: Path) -> dict[str, str]:
    """Build a minimal subprocess environment without host/proxy secrets."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(workspace_root),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


@dataclass
class _BackgroundTask:
    task_id: str
    command: str
    proc: asyncio.subprocess.Process
    output_chunks: list[str] = field(default_factory=list)
    reader_task: asyncio.Task[None] | None = None


def create_sandbox_app(*, workspace_root: Path, auth_secret: str) -> FastAPI:
    """Create the authenticated sandbox sidecar FastAPI application."""
    root = workspace_root.resolve()
    app = FastAPI(title="llm-proxy-sandbox", docs_url=None, redoc_url=None)
    app.add_middleware(SidecarAuthMiddleware, secret=auth_secret)

    bg_tasks: dict[str, _BackgroundTask] = {}

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "workspace": str(root)}

    @app.post("/v1/files/list", response_model=ListFilesResponse)
    async def list_files(req: ListFilesRequest) -> ListFilesResponse:
        base = _resolve_confined_path(root, req.subdir, allow_root=True)
        if not base.is_dir():
            raise HTTPException(status_code=404, detail="Directory not found.")
        files: list[str] = []
        truncated = False
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                files.append(full.relative_to(root).as_posix())
                if len(files) >= req.max_entries:
                    truncated = True
                    return ListFilesResponse(files=files, truncated=truncated)
        return ListFilesResponse(files=files, truncated=truncated)

    @app.post("/v1/files/read", response_model=FileReadResponse)
    async def read_file(req: FileReadRequest) -> FileReadResponse:
        target = _resolve_confined_path(root, req.path)
        text = _assert_text_file(target).decode("utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        start = max(1, req.start_line or 1)
        end = min(total, req.end_line or total) if total > 0 else 0
        sliced = "\n".join(lines[start - 1 : end]) if total > 0 else ""
        return FileReadResponse(
            path=target.relative_to(root).as_posix(),
            content=sliced,
            total_lines=total,
            start_line=start,
            end_line=end,
        )

    @app.post("/v1/files/write", response_model=FileWriteResponse)
    async def write_file(req: FileWriteRequest) -> FileWriteResponse:
        target = _resolve_confined_path(root, req.path)
        raw = req.content.encode("utf-8")
        if len(raw) > MAX_FILE_BYTES:
            raise HTTPException(status_code=400, detail="Content exceeds 1 MiB limit.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return FileWriteResponse(
            path=target.relative_to(root).as_posix(), bytes_written=len(raw)
        )

    @app.post("/v1/files/patch", response_model=FilePatchResponse)
    async def patch_file(req: FilePatchRequest) -> FilePatchResponse:
        target = _resolve_confined_path(root, req.path)
        text = _assert_text_file(target).decode("utf-8", errors="replace")
        if not req.old_text:
            raise HTTPException(status_code=400, detail="old_text must not be empty.")
        count = text.count(req.old_text)
        if count == 0:
            raise HTTPException(status_code=400, detail="old_text not found in file.")
        if not req.replace_all and count > 1:
            raise HTTPException(
                status_code=400,
                detail=f"old_text matched {count} times; provide more context or set replace_all=true.",
            )
        updated = (
            text.replace(req.old_text, req.new_text)
            if req.replace_all
            else text.replace(req.old_text, req.new_text, 1)
        )
        target.write_text(updated, encoding="utf-8")
        return FilePatchResponse(
            path=target.relative_to(root).as_posix(),
            applied=True,
            replacements=count if req.replace_all else 1,
        )

    @app.post("/v1/files/delete")
    async def delete_file(req: FileDeleteRequest) -> dict[str, str]:
        target = _resolve_confined_path(root, req.path)
        if not target.exists():
            raise HTTPException(status_code=404, detail="File not found.")
        if target.is_dir():
            raise HTTPException(status_code=400, detail="Refusing to delete a directory.")
        target.unlink()
        return {"deleted": target.relative_to(root).as_posix()}

    @app.post("/v1/files/move")
    async def move_file(req: FileMoveRequest) -> dict[str, str]:
        src = _resolve_confined_path(root, req.src_path)
        dst = _resolve_confined_path(root, req.dst_path)
        if not src.exists():
            raise HTTPException(status_code=404, detail="Source file not found.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        return {
            "src_path": src.relative_to(root).as_posix(),
            "dst_path": dst.relative_to(root).as_posix(),
        }

    @app.post("/v1/files/grep", response_model=GrepResponse)
    async def grep_files(req: GrepRequest) -> GrepResponse:
        base = _resolve_confined_path(root, req.subdir, allow_root=True)
        try:
            rx = re.compile(req.pattern)
        except re.error as exc:
            raise HTTPException(status_code=400, detail=f"Invalid regex: {exc}") from exc
        matches: list[GrepMatch] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                try:
                    raw = _assert_text_file(full)
                except HTTPException:
                    continue
                rel = full.relative_to(root).as_posix()
                for line_no, line in enumerate(
                    raw.decode("utf-8", errors="replace").splitlines(), start=1
                ):
                    if rx.search(line):
                        matches.append(
                            GrepMatch(path=rel, line=line_no, text=line[:300])
                        )
                        if len(matches) >= req.max_matches:
                            return GrepResponse(matches=matches, truncated=True)
        return GrepResponse(matches=matches, truncated=False)

    @app.post("/v1/exec", response_model=ExecCommandResponse)
    async def exec_command(req: ExecCommandRequest) -> ExecCommandResponse:
        cwd = _resolve_confined_path(root, req.cwd, allow_root=True)
        if not cwd.is_dir():
            raise HTTPException(status_code=400, detail="Working directory does not exist.")
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            req.command,
            cwd=str(cwd),
            env=_scrubbed_env(root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        timed_out = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=req.timeout_seconds
            )
        except TimeoutError:
            timed_out = True
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            stdout_b, stderr_b = await proc.communicate()

        duration_ms = int((time.monotonic() - t0) * 1000)
        return ExecCommandResponse(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=stdout_b[:MAX_EXEC_OUTPUT_BYTES].decode("utf-8", errors="replace"),
            stderr=stderr_b[:MAX_EXEC_OUTPUT_BYTES].decode("utf-8", errors="replace"),
            timed_out=timed_out,
            duration_ms=duration_ms,
        )

    @app.post("/v1/tasks/start", response_model=BackgroundTaskStatusResponse)
    async def start_bg_task(
        req: BackgroundTaskStartRequest,
    ) -> BackgroundTaskStatusResponse:
        running_count = sum(1 for t in bg_tasks.values() if t.proc.returncode is None)
        if running_count >= MAX_BACKGROUND_TASKS:
            raise HTTPException(
                status_code=429,
                detail=f"Maximum concurrent background tasks ({MAX_BACKGROUND_TASKS}) reached.",
            )
        cwd = _resolve_confined_path(root, req.cwd, allow_root=True)
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            req.command,
            cwd=str(cwd),
            env=_scrubbed_env(root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        tid = uuid.uuid4().hex[:12]
        entry = _BackgroundTask(task_id=tid, command=req.command, proc=proc)

        async def _drain() -> None:
            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                entry.output_chunks.append(chunk.decode("utf-8", errors="replace"))
                if sum(len(c) for c in entry.output_chunks) > MAX_EXEC_OUTPUT_BYTES:
                    entry.output_chunks = entry.output_chunks[-16:]

        entry.reader_task = asyncio.create_task(_drain())
        bg_tasks[tid] = entry
        return BackgroundTaskStatusResponse(
            task_id=tid,
            command=req.command,
            running=proc.returncode is None,
            exit_code=proc.returncode,
            output_tail="",
        )

    @app.get("/v1/tasks/{task_id}", response_model=BackgroundTaskStatusResponse)
    async def get_bg_task(task_id: str) -> BackgroundTaskStatusResponse:
        entry = bg_tasks.get(task_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Background task not found.")
        return BackgroundTaskStatusResponse(
            task_id=entry.task_id,
            command=entry.command,
            running=entry.proc.returncode is None,
            exit_code=entry.proc.returncode,
            output_tail="".join(entry.output_chunks)[-8192:],
        )

    @app.post("/v1/tasks/{task_id}/stop", response_model=BackgroundTaskStatusResponse)
    async def stop_bg_task(task_id: str) -> BackgroundTaskStatusResponse:
        entry = bg_tasks.get(task_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Background task not found.")
        if entry.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                entry.proc.terminate()
            try:
                await asyncio.wait_for(entry.proc.wait(), timeout=3.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    entry.proc.kill()
                await entry.proc.wait()
        if entry.reader_task is not None and not entry.reader_task.done():
            entry.reader_task.cancel()
        return BackgroundTaskStatusResponse(
            task_id=entry.task_id,
            command=entry.command,
            running=False,
            exit_code=entry.proc.returncode,
            output_tail="".join(entry.output_chunks)[-8192:],
        )

    return app


def _create_default_app() -> FastAPI:  # pragma: no cover
    workspace = Path(os.environ.get("SANDBOX_WORKSPACE_ROOT", "/workspace"))
    secret = os.environ.get("SANDBOX_AUTH_SECRET", "")
    return create_sandbox_app(workspace_root=workspace, auth_secret=secret)

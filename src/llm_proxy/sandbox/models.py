"""Pydantic request and response contracts for the isolated sandbox sidecar (S2.3)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class FileReadRequest(BaseModel):
    path: str
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class FileReadResponse(BaseModel):
    path: str
    content: str
    total_lines: int
    start_line: int
    end_line: int


class FileWriteRequest(BaseModel):
    path: str
    content: str


class FileWriteResponse(BaseModel):
    path: str
    bytes_written: int


class FilePatchRequest(BaseModel):
    path: str
    old_text: str
    new_text: str
    replace_all: bool = False


class FilePatchResponse(BaseModel):
    path: str
    applied: bool
    replacements: int


class FileDeleteRequest(BaseModel):
    path: str


class FileMoveRequest(BaseModel):
    src_path: str
    dst_path: str


class ListFilesRequest(BaseModel):
    subdir: str = ""
    max_entries: int = Field(default=500, ge=1, le=5000)


class ListFilesResponse(BaseModel):
    files: list[str]
    truncated: bool = False


class GrepRequest(BaseModel):
    pattern: str
    subdir: str = ""
    max_matches: int = Field(default=100, ge=1, le=1000)


class GrepMatch(BaseModel):
    path: str
    line: int
    text: str


class GrepResponse(BaseModel):
    matches: list[GrepMatch]
    truncated: bool = False


class ExecCommandRequest(BaseModel):
    command: str
    cwd: str = ""
    timeout_seconds: float = Field(default=30.0, gt=0.0, le=120.0)


class ExecCommandResponse(BaseModel):
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    duration_ms: int = 0


class BackgroundTaskStartRequest(BaseModel):
    command: str
    cwd: str = ""


class BackgroundTaskStatusResponse(BaseModel):
    task_id: str
    command: str
    running: bool
    exit_code: int | None = None
    output_tail: str = ""

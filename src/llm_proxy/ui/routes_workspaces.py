"""Workspaces, single-use WebSocket ticket auth, Git checkpoints, and diagnostics routes (Epic 5)."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from llm_proxy.config import Settings
from llm_proxy.protocols import DatabaseProtocol
from llm_proxy.sandbox.git_checkpoints import (
    create_checkpoint,
    list_checkpoints,
    restore_checkpoint,
)
from llm_proxy.sandbox.lsp_bridge import collect_diagnostics


@dataclass
class _WsTicket:
    workspace_id: int
    actor: str
    expires_at: float


class WsTicketStore:
    """In-memory single-use, short-lived WebSocket authentication ticket store (S5.3)."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 30.0,
        max_tickets: int = 256,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = max(5.0, ttl_seconds)
        self._max_tickets = max(16, max_tickets)
        self._clock = clock
        self._tickets: dict[str, _WsTicket] = {}

    def _prune(self) -> None:
        now = self._clock()
        expired = [k for k, v in self._tickets.items() if v.expires_at <= now]
        for k in expired:
            del self._tickets[k]

    def issue(self, *, workspace_id: int, actor: str) -> str:
        """Issue a single-use random WebSocket ticket bound to ``workspace_id``."""
        self._prune()
        if len(self._tickets) >= self._max_tickets:
            oldest_key = next(iter(self._tickets))
            del self._tickets[oldest_key]
        token = secrets.token_urlsafe(24)
        self._tickets[token] = _WsTicket(
            workspace_id=workspace_id,
            actor=actor,
            expires_at=self._clock() + self._ttl,
        )
        return token

    def consume(self, token: str, *, workspace_id: int) -> str | None:
        """Consume a valid ticket once and return its actor, or None if invalid/expired."""
        self._prune()
        entry = self._tickets.pop(token, None)
        if entry is None:
            return None
        if entry.workspace_id != workspace_id or entry.expires_at <= self._clock():
            return None
        return entry.actor


class WorkspaceCreatePayload(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    root_path: str = Field(min_length=1, max_length=500)
    trust_preset: Literal["strict", "balanced", "autonomous"] = "balanced"
    linked_notebook_id: int | None = None


class WorkspaceUpdatePayload(BaseModel):
    trust_preset: Literal["strict", "balanced", "autonomous"] | None = None
    linked_notebook_id: int | None = None


class CheckpointRestorePayload(BaseModel):
    ref: str = Field(min_length=1, max_length=200)


def _resolve_workspace_dir(root_path: str, settings: Settings) -> Path:
    candidate = Path(root_path).resolve()
    allowed_root = settings.agent_workspace_root.strip()
    if allowed_root:
        base = Path(allowed_root).resolve()
        try:
            candidate.relative_to(base)
        except ValueError as exc:
            raise HTTPException(
                status_code=403,
                detail="Workspace root_path is outside configured agent_workspace_root.",
            ) from exc
    if not candidate.is_dir():
        raise HTTPException(status_code=404, detail="Workspace directory not found.")
    return candidate


def register_workspace_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    settings: Settings,
    ticket_store: WsTicketStore,
) -> None:
    """Register coding-agent workspace API endpoints on the UI router."""

    @router.get("/api/workspaces")
    async def api_list_workspaces() -> dict[str, Any]:
        workspaces = await db.list_workspaces()  # type: ignore[attr-defined]
        return {"workspaces": [w.model_dump(mode="json") for w in workspaces]}

    @router.post("/api/workspaces", status_code=201)
    async def api_create_workspace(payload: WorkspaceCreatePayload) -> dict[str, Any]:
        ws = await db.create_workspace(  # type: ignore[attr-defined]
            name=payload.name,
            root_path=payload.root_path,
            trust_preset=payload.trust_preset,
            linked_notebook_id=payload.linked_notebook_id,
        )
        return ws.model_dump(mode="json")

    @router.patch("/api/workspaces/{workspace_id}")
    async def api_update_workspace(
        workspace_id: int, payload: WorkspaceUpdatePayload
    ) -> dict[str, Any]:
        ws = await db.update_workspace(  # type: ignore[attr-defined]
            workspace_id,
            trust_preset=payload.trust_preset,
            linked_notebook_id=payload.linked_notebook_id,
        )
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        return ws.model_dump(mode="json")

    @router.post("/api/workspaces/{workspace_id}/ws-ticket")
    async def api_issue_ws_ticket(
        workspace_id: int, request: Request
    ) -> dict[str, str]:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        actor = str(getattr(request.state, "ui_actor", "ui-user") or "ui-user")
        ticket = ticket_store.issue(workspace_id=workspace_id, actor=actor)
        return {"ticket": ticket}

    @router.get("/api/workspaces/{workspace_id}/checkpoints")
    async def api_list_checkpoints(workspace_id: int) -> dict[str, Any]:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        ws_dir = _resolve_workspace_dir(ws.root_path, settings)
        cps = list_checkpoints(ws_dir)
        return {
            "checkpoints": [
                {
                    "ref": c.ref,
                    "label": c.label,
                    "kind": c.kind,
                    "created_at_epoch": c.created_at_epoch,
                }
                for c in cps
            ]
        }

    @router.post("/api/workspaces/{workspace_id}/checkpoints")
    async def api_create_checkpoint(workspace_id: int) -> dict[str, Any]:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        ws_dir = _resolve_workspace_dir(ws.root_path, settings)
        cp = create_checkpoint(ws_dir, label="manual")
        return {
            "ref": cp.ref,
            "label": cp.label,
            "kind": cp.kind,
            "created_at_epoch": cp.created_at_epoch,
        }

    @router.post("/api/workspaces/{workspace_id}/checkpoints/restore")
    async def api_restore_checkpoint(
        workspace_id: int, payload: CheckpointRestorePayload
    ) -> dict[str, str]:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        ws_dir = _resolve_workspace_dir(ws.root_path, settings)
        try:
            restore_checkpoint(ws_dir, payload.ref)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"restored": payload.ref}

    @router.get("/api/workspaces/{workspace_id}/diagnostics")
    async def api_workspace_diagnostics(workspace_id: int) -> dict[str, Any]:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        ws_dir = _resolve_workspace_dir(ws.root_path, settings)
        diags = await collect_diagnostics(ws_dir)
        return {
            "diagnostics": [
                {
                    "path": d.path,
                    "line": d.line,
                    "col": d.col,
                    "severity": d.severity,
                    "code": d.code,
                    "message": d.message,
                    "source": d.source,
                }
                for d in diags
            ]
        }

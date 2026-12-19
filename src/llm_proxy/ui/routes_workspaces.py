"""Workspaces, Web IDE partial, file CRUD, single-use WS ticket PTY bridge, checkpoints, and diagnostics (Epic 5)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from llm_proxy.config import Settings
from llm_proxy.protocols import DatabaseProtocol
from llm_proxy.sandbox.daemon import _SKIP_DIRS, MAX_FILE_BYTES
from llm_proxy.sandbox.git_checkpoints import (
    create_checkpoint,
    delete_checkpoint,
    list_checkpoints,
    restore_checkpoint,
)
from llm_proxy.sandbox.lsp_bridge import collect_diagnostics
from llm_proxy.sandbox.pty_manager import PtySessionManager

logger = logging.getLogger(__name__)


async def cleanup_conversation_checkpoints(
    db: DatabaseProtocol,
    conversation_id: int,
) -> int:
    """Delete workspace checkpoints referenced by a conversation before deleting it."""
    if not hasattr(db, "list_chat_messages") or not hasattr(db, "get_workspace"):
        return 0
    messages = await db.list_chat_messages(conversation_id)
    refs_by_ws: dict[int, set[str]] = {}
    for msg in messages:
        for seg in msg.segments or []:
            if not isinstance(seg, dict) or seg.get("type") != "checkpoint":
                continue
            ref = str(seg.get("ref") or "").strip()
            ws_raw = seg.get("workspace_id")
            if not ref or ws_raw is None:
                continue
            try:
                ws_id = int(ws_raw)
            except (TypeError, ValueError):
                continue
            refs_by_ws.setdefault(ws_id, set()).add(ref)
    if not refs_by_ws:
        return 0
    deleted = 0
    for ws_id, refs in refs_by_ws.items():
        ws = await db.get_workspace(ws_id)  # type: ignore[attr-defined]
        if ws is None or not getattr(ws, "root_path", ""):
            continue
        root = Path(ws.root_path)
        for ref in refs:
            try:
                if await asyncio.to_thread(delete_checkpoint, root, ref):
                    deleted += 1
            except (OSError, RuntimeError):
                logger.warning(
                    "Failed deleting checkpoint %s in workspace %s",
                    ref,
                    ws_id,
                    exc_info=True,
                )
    return deleted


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
    root_path: str = Field(default="", max_length=500)
    trust_preset: Literal["strict", "balanced", "autonomous"] = "balanced"
    linked_notebook_id: int | None = None


class WorkspaceUpdatePayload(BaseModel):
    trust_preset: Literal["strict", "balanced", "autonomous"] | None = None
    linked_notebook_id: int | None = None
    command_whitelist: list[str] | None = None


class WhitelistPatternPayload(BaseModel):
    pattern: str = Field(min_length=1, max_length=200)


class WhitelistUpdatePayload(BaseModel):
    old_pattern: str = Field(min_length=1, max_length=200)
    new_pattern: str = Field(min_length=1, max_length=200)


class ReviewActionPayload(BaseModel):
    path: str | None = Field(default=None, max_length=400)


class WorkspaceFileWritePayload(BaseModel):
    path: str = Field(min_length=1, max_length=400)
    content: str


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


def _resolve_confined_file(ws_dir: Path, rel_path: str) -> Path:
    cleaned = rel_path.strip()
    if not cleaned or Path(cleaned).is_absolute():
        raise HTTPException(status_code=400, detail="Relative file path is required.")
    candidate = (ws_dir / cleaned).resolve()
    try:
        rel = candidate.relative_to(ws_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Path escapes workspace root.") from exc
    if rel.parts and rel.parts[0] == ".git":
        raise HTTPException(status_code=400, detail="Access to .git internals is blocked.")
    return candidate


def _prepare_workspace_dir(
    name: str, root_path: str, settings: Settings
) -> Path:
    """Resolve and create a new project directory under configured agent_workspace_root."""
    allowed_root = settings.agent_workspace_root.strip()
    raw_path = root_path.strip()
    if allowed_root:
        base = Path(allowed_root).resolve()
        if not raw_path:
            slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip()).strip("-.") or "project"
            candidate = (base / slug).resolve()
        elif Path(raw_path).is_absolute():
            candidate = Path(raw_path).resolve()
        else:
            candidate = (base / raw_path).resolve()
        try:
            candidate.relative_to(base)
        except ValueError as exc:
            raise HTTPException(
                status_code=403,
                detail="Workspace root_path is outside configured agent_workspace_root.",
            ) from exc
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate
    if not raw_path:
        raise HTTPException(status_code=400, detail="root_path is required.")
    return _resolve_workspace_dir(raw_path, settings)


async def _require_workspace_dir(
    db: DatabaseProtocol, workspace_id: int, settings: Settings
) -> tuple[Any, Path]:
    """Fetch a workspace by ID and resolve its confined root directory."""
    ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
    if ws is None:
        raise HTTPException(status_code=404, detail="Workspace not found.")
    return ws, _resolve_workspace_dir(ws.root_path, settings)


def pick_default_strata_model(model_options: list[dict[str, str]]) -> str:
    """Return the option id of the first Strata model, or the first option if none match."""
    for opt in model_options:
        oid = str(opt.get("id") or "")
        label = str(opt.get("label") or "")
        if "strata" in oid.lower() or "strata" in label.lower():
            return oid
    return str(model_options[0].get("id") or "") if model_options else ""


async def build_workspace_page_context(
    db: DatabaseProtocol,
    *,
    workspace_id: int | None = None,
    conversation_id: int | None = None,
    new: int = 0,
    new_chat: int = 0,
    mount_path: str = "/ui",
    status_cache: Any = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Build template context for the Workspace IDE, including per-project chat history."""
    from llm_proxy.catalog import build_model_catalog
    from llm_proxy.ui.builtin_tools import available_builtin_tool_options
    from llm_proxy.ui.sidebar import build_sidebar_context

    workspaces = await db.list_workspaces()  # type: ignore[attr-defined]
    effective_ws_id = workspace_id
    if effective_ws_id is None and workspaces:
        effective_ws_id = workspaces[0].id

    ws_convs: list[Any] = (
        await db.list_conversations(limit=50, workspace_id=effective_ws_id)
        if effective_ws_id is not None
        else []
    )
    active_conv = None
    if not new_chat:
        if conversation_id is not None:
            cand = await db.get_conversation(conversation_id)
            if cand is not None and (
                cand.workspace_id is None or cand.workspace_id == effective_ws_id
            ):
                active_conv = cand
        if active_conv is None and ws_convs:
            active_conv = ws_convs[0]

    instances, sb_ctx, all_mcp_servers = await asyncio.gather(
        db.list_instances(),
        build_sidebar_context(
            db,
            active_conversation=active_conv,
            active_workspace_id=effective_ws_id,
            workspace_conversations=ws_convs,
        ),
        db.list_mcp_servers(),
    )
    messages = (
        await db.list_chat_messages(active_conv.id) if active_conv is not None else []
    )
    catalog = build_model_catalog(instances, disambiguate_duplicates=True)
    model_options = [{"id": entry.option_id, "label": entry.label} for entry in catalog]
    node_status_map: dict[str, tuple[bool, bool]] = {}
    if status_cache is not None:
        node_names = {inst.node_name for inst in instances if inst.node_name}
        node_names.update(m.node_name for m in messages if m.node_name)
        for n in node_names:
            snap = status_cache.get(n)
            if snap is not None:
                node_status_map[n] = snap

    return {
        **sb_ctx,
        "active_tab": "workspace",
        "workspaces": workspaces,
        "active_workspace_id": effective_ws_id,
        "active_conversation": active_conv,
        "messages": messages,
        "show_create_form": bool(new),
        "model_options": model_options,
        "default_agent_model": pick_default_strata_model(model_options),
        "node_status_map": node_status_map,
        "mcp_servers": [s for s in all_mcp_servers if s.enabled and s.cached_tools],
        "builtin_tool_options": (
            available_builtin_tool_options(settings) if settings is not None else []
        ),
        "agent_allow_terminal": bool(settings.agent_allow_terminal) if settings else False,
        "mount_path": mount_path,
    }


def register_workspace_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    settings: Settings,
    ticket_store: WsTicketStore,
    templates: Jinja2Templates | None = None,
    status_cache: Any = None,
    mount_path: str = "/ui",
) -> None:
    """Register coding-agent workspace HTML partial, API endpoints, and WS terminal bridge."""

    @router.get("/partials/workspace", response_class=HTMLResponse)
    async def workspace_panel_partial(
        request: Request,
        workspace_id: int | None = None,
        conversation_id: int | None = None,
        new: int = 0,
        new_chat: int = 0,
    ) -> HTMLResponse:
        if templates is None:
            return HTMLResponse('<section id="workspace-ide-panel"></section>')
        ctx = await build_workspace_page_context(
            db,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            new=new,
            new_chat=new_chat,
            mount_path=mount_path,
            status_cache=status_cache,
            settings=settings,
        )
        ctx["oob"] = True
        return templates.TemplateResponse(request, "_workspace_panel.html", ctx)

    @router.post(
        "/partials/workspace/{workspace_id}/chats/new",
        response_class=HTMLResponse,
    )
    async def workspace_new_chat_partial(
        request: Request, workspace_id: int
    ) -> HTMLResponse:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        conv = await db.create_conversation(
            title="New Chat",
            workspace_id=workspace_id,
        )
        if templates is None:
            return HTMLResponse('<section id="workspace-ide-panel"></section>')
        ctx = await build_workspace_page_context(
            db,
            workspace_id=workspace_id,
            conversation_id=conv.id,
            mount_path=mount_path,
            status_cache=status_cache,
            settings=settings,
        )
        ctx["oob"] = True
        return templates.TemplateResponse(request, "_workspace_panel.html", ctx)

    @router.post(
        "/partials/workspace/{workspace_id}/chats/{conversation_id}/delete",
        response_class=HTMLResponse,
    )
    async def workspace_delete_chat_partial(
        request: Request, workspace_id: int, conversation_id: int
    ) -> HTMLResponse:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        conv = await db.get_conversation(conversation_id)
        if conv is not None and conv.workspace_id == workspace_id:
            await cleanup_conversation_checkpoints(db, conversation_id)
            await db.delete_conversation(conversation_id)
        if templates is None:
            return HTMLResponse('<section id="workspace-ide-panel"></section>')
        ctx = await build_workspace_page_context(
            db,
            workspace_id=workspace_id,
            mount_path=mount_path,
            status_cache=status_cache,
            settings=settings,
        )
        ctx["oob"] = True
        return templates.TemplateResponse(request, "_workspace_panel.html", ctx)

    @router.get("/api/workspaces")
    async def api_list_workspaces() -> dict[str, Any]:
        workspaces = await db.list_workspaces()  # type: ignore[attr-defined]
        return {"workspaces": [w.model_dump(mode="json") for w in workspaces]}

    @router.post("/api/workspaces", status_code=201)
    async def api_create_workspace(payload: WorkspaceCreatePayload) -> dict[str, Any]:
        resolved_dir = _prepare_workspace_dir(
            payload.name, payload.root_path, settings
        )
        ws = await db.create_workspace(  # type: ignore[attr-defined]
            name=payload.name,
            root_path=str(resolved_dir),
            trust_preset=payload.trust_preset,
            linked_notebook_id=payload.linked_notebook_id,
        )
        return ws.model_dump(mode="json")

    @router.patch("/api/workspaces/{workspace_id}")
    async def api_update_workspace(
        workspace_id: int, payload: WorkspaceUpdatePayload
    ) -> dict[str, Any]:
        normalized_wl: list[str] | None = None
        if payload.command_whitelist is not None:
            from llm_proxy.ui.policy_engine import normalize_whitelist_pattern

            normalized_wl = []
            for raw in payload.command_whitelist:
                try:
                    pat = normalize_whitelist_pattern(raw)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if pat not in normalized_wl:
                    normalized_wl.append(pat)
        ws = await db.update_workspace(  # type: ignore[attr-defined]
            workspace_id,
            trust_preset=payload.trust_preset,
            linked_notebook_id=payload.linked_notebook_id,
            command_whitelist=normalized_wl,
        )
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        return ws.model_dump(mode="json")

    @router.get("/api/workspaces/{workspace_id}/whitelist")
    async def api_get_workspace_whitelist(workspace_id: int) -> dict[str, Any]:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        return {"workspace_id": ws.id, "command_whitelist": ws.command_whitelist}

    @router.post("/api/workspaces/{workspace_id}/whitelist")
    async def api_add_workspace_whitelist(
        workspace_id: int, payload: WhitelistPatternPayload
    ) -> dict[str, Any]:
        from llm_proxy.ui.policy_engine import normalize_whitelist_pattern

        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        try:
            pattern = normalize_whitelist_pattern(payload.pattern)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updated = list(ws.command_whitelist)
        if pattern not in updated:
            updated.append(pattern)
        saved = await db.update_workspace(workspace_id, command_whitelist=updated)  # type: ignore[attr-defined]
        assert saved is not None
        return {"workspace_id": saved.id, "command_whitelist": saved.command_whitelist}

    @router.patch("/api/workspaces/{workspace_id}/whitelist")
    async def api_update_workspace_whitelist(
        workspace_id: int, payload: WhitelistUpdatePayload
    ) -> dict[str, Any]:
        from llm_proxy.ui.policy_engine import normalize_whitelist_pattern

        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        old_target = " ".join(payload.old_pattern.strip().split())
        try:
            new_pattern = normalize_whitelist_pattern(payload.new_pattern)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updated: list[str] = []
        replaced = False
        for existing in ws.command_whitelist:
            if existing == old_target:
                if not replaced and new_pattern not in updated:
                    updated.append(new_pattern)
                    replaced = True
            elif existing not in updated:
                updated.append(existing)
        if not replaced and new_pattern not in updated:
            updated.append(new_pattern)
        saved = await db.update_workspace(workspace_id, command_whitelist=updated)  # type: ignore[attr-defined]
        assert saved is not None
        return {"workspace_id": saved.id, "command_whitelist": saved.command_whitelist}

    @router.delete("/api/workspaces/{workspace_id}/whitelist")
    async def api_delete_workspace_whitelist(
        workspace_id: int, payload: WhitelistPatternPayload
    ) -> dict[str, Any]:
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            raise HTTPException(status_code=404, detail="Workspace not found.")
        target = " ".join(payload.pattern.strip().split())
        updated = [p for p in ws.command_whitelist if p != target]
        saved = await db.update_workspace(workspace_id, command_whitelist=updated)  # type: ignore[attr-defined]
        assert saved is not None
        return {"workspace_id": saved.id, "command_whitelist": saved.command_whitelist}

    @router.post("/api/workspaces/{workspace_id}/review/{review_id}/{action}")
    async def api_workspace_review_action(
        workspace_id: int,
        review_id: str,
        action: Literal["keep", "undo"],
        payload: ReviewActionPayload | None = None,
    ) -> dict[str, Any]:
        """Keep or Undo end-of-turn workspace file edits from a Copilot review segment."""
        _, ws_dir = await _require_workspace_dir(db, workspace_id, settings)
        target_path = (
            payload.path.strip()
            if payload is not None and payload.path and payload.path.strip()
            else None
        )
        convs = await db.list_conversations(limit=50, workspace_id=workspace_id)
        for conv in convs:
            msgs = await db.list_chat_messages(conv.id)
            for msg in msgs:
                if not msg.segments:
                    continue
                updated_segments: list[dict[str, Any]] = []
                matched_seg: dict[str, Any] | None = None
                for seg in msg.segments:
                    if (
                        isinstance(seg, dict)
                        and seg.get("type") == "copilot_review"
                        and str(seg.get("review_id") or "") == review_id
                    ):
                        new_seg = {**seg}
                        new_files: list[dict[str, Any]] = []
                        for fentry in seg.get("files") or []:
                            if not isinstance(fentry, dict):
                                continue
                            f_copy = {**fentry}
                            rel = str(f_copy.get("path") or "")
                            if target_path is None or rel == target_path:
                                if action == "undo":
                                    confined = _resolve_confined_file(ws_dir, rel)
                                    if bool(f_copy.get("existed")):
                                        confined.parent.mkdir(
                                            parents=True, exist_ok=True
                                        )
                                        confined.write_text(
                                            str(f_copy.get("original_content") or ""),
                                            encoding="utf-8",
                                        )
                                    elif confined.is_file():
                                        confined.unlink()
                                    f_copy["status"] = "undone"
                                else:
                                    f_copy["status"] = "kept"
                            new_files.append(f_copy)
                        new_seg["files"] = new_files
                        statuses = {
                            str(f.get("status") or "pending") for f in new_files
                        }
                        if "pending" in statuses:
                            new_seg["status"] = "pending"
                        elif statuses == {"kept"}:
                            new_seg["status"] = "kept"
                        elif statuses == {"undone"}:
                            new_seg["status"] = "undone"
                        else:
                            new_seg["status"] = "resolved"
                        matched_seg = new_seg
                        updated_segments.append(new_seg)
                    else:
                        updated_segments.append(seg)
                if matched_seg is not None:
                    await db.update_chat_message(msg.id, segments=updated_segments)
                    return {
                        "ok": True,
                        "action": action,
                        "review_id": review_id,
                        "status": matched_seg["status"],
                        "files": [
                            {"path": f.get("path"), "status": f.get("status")}
                            for f in matched_seg.get("files") or []
                        ],
                    }
        raise HTTPException(status_code=404, detail="Review not found.")

    @router.get("/api/workspaces/{workspace_id}/files")
    async def api_workspace_files(workspace_id: int) -> dict[str, Any]:
        _, ws_dir = await _require_workspace_dir(db, workspace_id, settings)
        files: list[str] = []
        for dirpath, dirnames, filenames in os.walk(ws_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for fname in sorted(filenames):
                files.append((Path(dirpath) / fname).relative_to(ws_dir).as_posix())
                if len(files) >= 500:
                    return {"files": files, "truncated": True}
        return {"files": files, "truncated": False}

    @router.get("/api/workspaces/{workspace_id}/files/read")
    async def api_workspace_file_read(
        workspace_id: int, path: str = Query(..., min_length=1)
    ) -> dict[str, Any]:
        _, ws_dir = await _require_workspace_dir(db, workspace_id, settings)
        target = _resolve_confined_file(ws_dir, path)
        if not target.is_file():
            raise HTTPException(status_code=404, detail="File not found.")
        if target.stat().st_size > MAX_FILE_BYTES:
            raise HTTPException(status_code=400, detail="File exceeds 1 MiB text limit.")
        raw = target.read_bytes()
        if b"\x00" in raw[:8192]:
            raise HTTPException(status_code=400, detail="Binary files are not supported.")
        return {
            "path": target.relative_to(ws_dir).as_posix(),
            "content": raw.decode("utf-8", errors="replace"),
        }

    @router.post("/api/workspaces/{workspace_id}/files/write")
    async def api_workspace_file_write(
        workspace_id: int, payload: WorkspaceFileWritePayload
    ) -> dict[str, Any]:
        _, ws_dir = await _require_workspace_dir(db, workspace_id, settings)
        target = _resolve_confined_file(ws_dir, payload.path)
        raw = payload.content.encode("utf-8")
        if len(raw) > MAX_FILE_BYTES:
            raise HTTPException(status_code=400, detail="Content exceeds 1 MiB limit.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return {
            "path": target.relative_to(ws_dir).as_posix(),
            "bytes_written": len(raw),
        }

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
        _, ws_dir = await _require_workspace_dir(db, workspace_id, settings)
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
        _, ws_dir = await _require_workspace_dir(db, workspace_id, settings)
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
        _, ws_dir = await _require_workspace_dir(db, workspace_id, settings)
        try:
            restore_checkpoint(ws_dir, payload.ref)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"restored": payload.ref}

    @router.get("/api/workspaces/{workspace_id}/diagnostics")
    async def api_workspace_diagnostics(workspace_id: int) -> dict[str, Any]:
        _, ws_dir = await _require_workspace_dir(db, workspace_id, settings)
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


def build_workspace_ws_router(
    *,
    db: DatabaseProtocol,
    settings: Settings,
    ticket_store: WsTicketStore,
    mount_path: str = "/ui",
) -> APIRouter:
    """Create a dedicated WebSocket router authenticated via single-use ``WsTicketStore``."""
    ws_router = APIRouter(prefix=mount_path, include_in_schema=False)

    @ws_router.websocket("/api/workspaces/{workspace_id}/terminal")
    async def ws_workspace_terminal(
        websocket: WebSocket,
        workspace_id: int,
        ticket: str = Query(""),
    ) -> None:
        await websocket.accept()
        actor = ticket_store.consume(ticket, workspace_id=workspace_id)
        if actor is None:
            await websocket.send_text("Unauthorized: invalid or expired terminal ticket.")
            await websocket.close(code=1008)
            return
        ws = await db.get_workspace(workspace_id)  # type: ignore[attr-defined]
        if ws is None:
            await websocket.send_text("Workspace not found.")
            await websocket.close(code=1008)
            return
        try:
            ws_dir = _resolve_workspace_dir(ws.root_path, settings)
        except HTTPException:
            await websocket.send_text("Workspace directory unavailable.")
            await websocket.close(code=1008)
            return

        mgr = PtySessionManager(workspace_root=ws_dir, max_sessions=1)
        sid = mgr.create_session()

        async def _pump_output() -> None:
            while True:
                chunk = mgr.read_available(sid)
                if chunk:
                    await websocket.send_text(chunk.decode("utf-8", errors="replace"))
                await asyncio.sleep(0.03)

        pump_task = asyncio.create_task(_pump_output())
        try:
            while True:
                data = await websocket.receive_text()
                mgr.write(sid, data.encode("utf-8"))
        except WebSocketDisconnect:
            pass
        finally:
            pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump_task
            mgr.close_all()

    return ws_router

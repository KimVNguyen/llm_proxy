"""HTMX Chat UI routes, persistent background turns, and SSE stream relay."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from llm_proxy.catalog import build_model_catalog, parse_model_selection
from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.security import actor_from_request
from llm_proxy.ui.builtin_tools import available_builtin_tool_options
from llm_proxy.ui.chat_attachments import (
    AttachmentValidationError,
    parse_uploaded_attachments,
)
from llm_proxy.ui.chat_runner import ChatTurnRunner
from llm_proxy.ui.chat_service import (
    ChatStreamJob,
    ChatStreamManager,
    format_conversation_markdown,
)
from llm_proxy.ui.sidebar import build_sidebar_context
from llm_proxy.upstream import format_sse_event

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
_TRUTHY_FORM_FLAGS = frozenset({"1", "true", "on", "yes"})


def _is_form_flag_enabled(value: str | None) -> bool:
    """Return True when an optional HTML form checkbox/flag value is enabled."""
    return bool(value and value.strip().lower() in _TRUTHY_FORM_FLAGS)


async def build_chat_context(
    db: DatabaseProtocol,
    self_conv_id: int | None = None,
    *,
    mount_path: str,
    chat_limit: int = 50,
    chat_query: str = "",
    status_cache: Any = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Assemble Chat panel template context with model options and conversation history."""
    instances, sidebar_ctx, all_mcp_servers = await asyncio.gather(
        db.list_instances(),
        build_sidebar_context(
            db,
            chat_limit=chat_limit,
            chat_query=chat_query,
        ),
        db.list_mcp_servers(),
    )
    conversations = sidebar_ctx["conversations"]
    catalog = build_model_catalog(instances, disambiguate_duplicates=True)
    model_options = [{"id": entry.option_id, "label": entry.label} for entry in catalog]

    active_conv = None
    if self_conv_id is not None:
        active_conv = await db.get_conversation(self_conv_id)
    if active_conv is None and conversations:
        active_conv = conversations[0]
    sidebar_ctx["active_conversation"] = active_conv

    messages = (
        await db.list_chat_messages(active_conv.id) if active_conv is not None else []
    )
    node_status_map: dict[str, tuple[bool, bool]] = {}
    if status_cache is not None:
        node_names = {inst.node_name for inst in instances if inst.node_name}
        node_names.update(m.node_name for m in messages if m.node_name)
        for n in node_names:
            snap = status_cache.get(n)
            if snap is not None:
                node_status_map[n] = snap
    return {
        "mount_path": mount_path,
        "active_tab": "chat",
        **sidebar_ctx,
        "messages": messages,
        "model_options": model_options,
        "node_status_map": node_status_map,
        "mcp_servers": [s for s in all_mcp_servers if s.enabled and s.cached_tools],
        "builtin_tool_options": (
            available_builtin_tool_options(settings) if settings is not None else []
        ),
    }


def register_chat_routes(
    router: APIRouter,
    *,
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    chat_manager: ChatStreamManager,
    settings: Settings,
    templates: Jinja2Templates,
    mount_path: str,
) -> None:
    """Register Chat HTMX partials and persistent SSE endpoints on router."""

    @router.get("/partials/chat/sidebar", response_class=HTMLResponse)
    async def chat_sidebar_partial(
        request: Request,
        active_id: int | None = None,
        active_notebook_id: int | None = None,
        active_workspace_id: int | None = None,
        limit: int = 50,
        q: str = "",
    ) -> HTMLResponse:
        active_notebook = (
            await db.get_notebook(active_notebook_id)
            if active_notebook_id is not None
            else None
        )
        sidebar_ctx = await build_sidebar_context(
            db,
            active_notebook=active_notebook,
            active_workspace_id=active_workspace_id,
            chat_limit=limit,
            chat_query=q,
        )
        conversations = sidebar_ctx["conversations"]
        nb_convs = sidebar_ctx["notebook_conversations"]
        ws_convs = sidebar_ctx["workspace_conversations"]
        if active_id is not None:
            active_conv = await db.get_conversation(active_id)
        elif active_notebook is not None:
            active_conv = nb_convs[0] if nb_convs else None
        elif active_workspace_id is not None:
            active_conv = ws_convs[0] if ws_convs else None
        else:
            active_conv = conversations[0] if conversations else None
        sidebar_ctx["active_conversation"] = active_conv
        resolved_tab = (
            "notebooks"
            if active_notebook is not None
            else ("workspace" if active_workspace_id is not None else "chat")
        )
        return templates.TemplateResponse(
            request=request,
            name="_sidebar_chats.html",
            context={
                "mount_path": mount_path,
                "active_tab": resolved_tab,
                **sidebar_ctx,
                "oob": False,
            },
        )

    @router.get("/partials/chat", response_class=HTMLResponse)
    async def chat_partial(
        request: Request,
        conversation_id: int | None = None,
    ) -> HTMLResponse:
        ctx = await build_chat_context(
            db,
            conversation_id,
            mount_path=mount_path,
            status_cache=getattr(request.app.state, "status_cache", None),
            settings=settings,
        )
        ctx["oob"] = True
        return templates.TemplateResponse(
            request=request,
            name="_chat_panel.html",
            context=ctx,
        )

    @router.post("/partials/chat/new", response_class=HTMLResponse)
    async def new_chat_partial(
        request: Request,
        model: str = Form(""),
        system_prompt: str = Form(""),
        temperature: str = Form("0.7"),
    ) -> HTMLResponse:
        try:
            temp_val = max(0.0, min(2.0, float(temperature)))
        except ValueError:
            temp_val = 0.7
        selected_inst, clean_model = parse_model_selection(model)
        stored_model = (
            f"{selected_inst}::{clean_model}"
            if (selected_inst and clean_model)
            else clean_model
        )
        conv = await db.create_conversation(
            title="New Chat",
            model=stored_model,
            system_prompt=system_prompt,
            temperature=temp_val,
        )
        ctx = await build_chat_context(
            db,
            conv.id,
            mount_path=mount_path,
            status_cache=getattr(request.app.state, "status_cache", None),
            settings=settings,
        )
        ctx["oob"] = True
        return templates.TemplateResponse(
            request=request,
            name="_chat_panel.html",
            context=ctx,
        )

    @router.post("/partials/chat/{conversation_id}/rename", response_class=HTMLResponse)
    async def rename_chat_partial(
        request: Request,
        conversation_id: int,
        title: str = Form(""),
    ) -> HTMLResponse:
        cleaned_title = title.strip()[:120]
        if cleaned_title:
            await db.update_conversation(conversation_id, title=cleaned_title)
        active_conv = await db.get_conversation(conversation_id)
        active_nb = (
            await db.get_notebook(active_conv.notebook_id)
            if active_conv is not None and active_conv.notebook_id is not None
            else None
        )
        sidebar_ctx = await build_sidebar_context(
            db,
            active_conversation=active_conv,
            active_notebook=active_nb,
        )
        return templates.TemplateResponse(
            request=request,
            name="_sidebar_chats.html",
            context={
                "mount_path": mount_path,
                "active_tab": "notebooks" if active_nb is not None else "chat",
                **sidebar_ctx,
                "oob": False,
            },
        )

    @router.delete("/partials/chat/{conversation_id}", response_class=HTMLResponse)
    async def delete_chat_partial(
        request: Request,
        conversation_id: int,
    ) -> HTMLResponse:
        from llm_proxy.ui.routes_workspaces import cleanup_conversation_checkpoints

        await cleanup_conversation_checkpoints(db, conversation_id)
        await db.delete_conversation(conversation_id)
        ctx = await build_chat_context(
            db,
            mount_path=mount_path,
            status_cache=getattr(request.app.state, "status_cache", None),
            settings=settings,
        )
        ctx["oob"] = True
        return templates.TemplateResponse(
            request=request,
            name="_chat_panel.html",
            context=ctx,
        )

    async def _iterate_turn_stream(
        request: Request,
        *,
        conv: Any,
        selected_instance: str | None,
        chosen_model: str,
        system_prompt: str,
        temperature: float,
        keep_awake: bool,
        mcp_servers: list[str] | None = None,
        builtin_tools: list[str] | None = None,
        notebook_id: int | None = None,
        active_source_id: int | None = None,
        workspace_id: int | None = None,
        workspace_root: str | None = None,
        fast_write_finish: bool = False,
        agent_mode: str = "build",
    ) -> AsyncIterator[bytes]:
        """Create a fresh assistant message, launch background runner, and yield SSE events."""
        assistant_msg = await db.add_chat_message(
            conv.id,
            role="assistant",
            content="",
            status="streaming",
            model=chosen_model,
        )
        yield format_sse_event(
            "conversation",
            {"id": conv.id, "title": conv.title, "assistant_id": assistant_msg.id},
        )

        app_state = request.app.state
        selector = getattr(app_state, "node_selector", None) or NodeSelector(db)
        app_http: httpx.AsyncClient | None = getattr(app_state, "http_client", None)
        runner = ChatTurnRunner(
            db=db,
            power_manager=power_manager,
            chat_manager=chat_manager,
            settings=settings,
            selector=selector,
            app_state=app_state,
            http_client=app_http,
        )
        conv_id = conv.id
        conv_summary = conv.summary
        conv_summary_through = conv.summary_through_message_id

        async def _run_background(job: ChatStreamJob) -> None:
            await runner.run(
                job,
                conv_id=conv_id,
                conv_summary=conv_summary,
                conv_summary_through=conv_summary_through,
                assistant_msg=assistant_msg,
                selected_instance=selected_instance,
                chosen_model=chosen_model,
                system_prompt=system_prompt,
                temperature=temperature,
                keep_awake=keep_awake,
                mcp_servers=mcp_servers,
                builtin_tools=builtin_tools,
                actor=actor_from_request(request),
                notebook_id=notebook_id,
                active_source_id=active_source_id,
                workspace_id=workspace_id,
                workspace_root=workspace_root,
                fast_write_finish=fast_write_finish,
                agent_mode=agent_mode,
            )

        job_ref, queue = chat_manager.start_job(assistant_msg.id, _run_background)
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                evt_name, evt_data = item
                yield format_sse_event(evt_name, evt_data)
        finally:
            job_ref.subscribers.discard(queue)

    @router.post("/chat/send")
    async def chat_send(
        request: Request,
        conversation_id: str = Form(""),
        model: str = Form(""),
        system_prompt: str = Form(""),
        temperature: str = Form("0.7"),
        message: str = Form(""),
        keep_awake: str | None = Form(None),
        mcp_servers: Annotated[list[str] | None, Form()] = None,
        builtin_tools: Annotated[list[str] | None, Form()] = None,
        notebook_id: Annotated[str, Form()] = "",
        active_source_id: Annotated[str, Form()] = "",
        workspace_id: Annotated[str, Form()] = "",
        fast_write_finish: Annotated[str | None, Form()] = None,
        agent_mode: Annotated[str, Form()] = "build",
        files: Annotated[list[UploadFile] | None, File()] = None,
    ) -> StreamingResponse:
        user_text = message.strip()
        attachment_segments: list[dict[str, Any]] = []
        attachment_error: str | None = None
        try:
            attachment_segments = await parse_uploaded_attachments(files)
        except AttachmentValidationError as exc:
            attachment_error = str(exc)
        selected_instance, chosen_model = parse_model_selection(model)
        stored_conv_model = (
            f"{selected_instance}::{chosen_model}"
            if (selected_instance and chosen_model)
            else chosen_model
        )
        try:
            temp_val = max(0.0, min(2.0, float(temperature)))
        except ValueError:
            temp_val = 0.7

        async def _event_stream() -> AsyncIterator[bytes]:
            if attachment_error is not None:
                yield format_sse_event("error", {"message": attachment_error})
                return
            if not user_text and not attachment_segments:
                yield format_sse_event("error", {"message": "Message cannot be empty."})
                return

            parsed_notebook_id = (
                int(notebook_id.strip()) if notebook_id.strip().isdigit() else None
            )
            parsed_active_source_id = (
                int(active_source_id.strip())
                if active_source_id.strip().isdigit()
                else None
            )
            parsed_ws_id = (
                int(workspace_id.strip()) if workspace_id.strip().isdigit() else None
            )
            scoped_ws_root: str | None = None
            effective_builtin_tools = list(builtin_tools) if builtin_tools else []
            if parsed_ws_id is not None and hasattr(db, "get_workspace"):
                ws_rec = await db.get_workspace(parsed_ws_id)  # type: ignore[attr-defined]
                if ws_rec is not None:
                    from llm_proxy.ui.routes_workspaces import _resolve_workspace_dir

                    scoped_ws_root = str(_resolve_workspace_dir(ws_rec.root_path, settings))
                    if "files" not in effective_builtin_tools:
                        effective_builtin_tools.append("files")
                    if settings.agent_allow_terminal and "terminal" not in effective_builtin_tools:
                        effective_builtin_tools.append("terminal")
                    if settings.web_search_provider != "none" and "web" not in effective_builtin_tools:
                        effective_builtin_tools.append("web")

            title_seed = user_text or (
                str(attachment_segments[0].get("name") or "Attachment")
                if attachment_segments
                else "New Chat"
            )
            conv = None
            if conversation_id.strip().isdigit():
                conv = await db.get_conversation(int(conversation_id.strip()))
            if conv is None:
                auto_title = title_seed[:48] + ("…" if len(title_seed) > 48 else "")
                conv = await db.create_conversation(
                    title=auto_title,
                    model=stored_conv_model,
                    system_prompt=system_prompt,
                    temperature=temp_val,
                    notebook_id=parsed_notebook_id,
                    workspace_id=parsed_ws_id,
                )
            else:
                updated_title = (
                    title_seed[:48] + ("…" if len(title_seed) > 48 else "")
                    if conv.title == "New Chat"
                    else None
                )
                conv = await db.update_conversation(
                    conv.id,
                    title=updated_title,
                    model=stored_conv_model,
                    system_prompt=system_prompt,
                    temperature=temp_val,
                )
                if conv is None:
                    yield format_sse_event(
                        "error", {"message": "Conversation not found."}
                    )
                    return

            await db.add_chat_message(
                conv.id,
                role="user",
                content=user_text,
                model=chosen_model,
                segments=attachment_segments,
            )
            conv_notebook_id = (
                conv.notebook_id if conv.notebook_id is not None else parsed_notebook_id
            )
            async for frame in _iterate_turn_stream(
                request,
                conv=conv,
                selected_instance=selected_instance,
                chosen_model=chosen_model,
                system_prompt=system_prompt,
                temperature=temp_val,
                keep_awake=keep_awake is not None,
                mcp_servers=mcp_servers,
                builtin_tools=effective_builtin_tools or None,
                notebook_id=conv_notebook_id,
                active_source_id=parsed_active_source_id,
                workspace_id=conv.workspace_id,
                workspace_root=scoped_ws_root,
                fast_write_finish=_is_form_flag_enabled(fast_write_finish),
                agent_mode=agent_mode,
            ):
                yield frame

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    async def _stream_existing_turn(
        request: Request,
        *,
        conv: Any,
        selected_instance: str | None,
        chosen_model: str,
        system_prompt: str,
        temperature: str,
        keep_awake: str | None,
        mcp_servers: list[str] | None = None,
        builtin_tools: list[str] | None = None,
        fast_write_finish: bool = False,
    ) -> StreamingResponse:
        """Create a fresh assistant message for an existing conversation and stream SSE."""
        try:
            temp_val = max(0.0, min(2.0, float(temperature)))
        except ValueError:
            temp_val = 0.7

        return StreamingResponse(
            _iterate_turn_stream(
                request,
                conv=conv,
                selected_instance=selected_instance,
                chosen_model=chosen_model,
                system_prompt=system_prompt,
                temperature=temp_val,
                keep_awake=keep_awake is not None,
                mcp_servers=mcp_servers,
                builtin_tools=builtin_tools,
                notebook_id=conv.notebook_id,
                fast_write_finish=fast_write_finish,
            ),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    @router.post("/chat/{conversation_id}/regenerate")
    async def chat_regenerate(
        request: Request,
        conversation_id: int,
        model: str = Form(""),
        system_prompt: str = Form(""),
        temperature: str = Form("0.7"),
        keep_awake: str | None = Form(None),
        mcp_servers: Annotated[list[str] | None, Form()] = None,
        builtin_tools: Annotated[list[str] | None, Form()] = None,
        fast_write_finish: str | None = Form(None),
    ) -> StreamingResponse:
        conv = await db.get_conversation(conversation_id)
        if conv is None:

            async def _not_found() -> AsyncIterator[bytes]:
                yield format_sse_event("error", {"message": "Conversation not found."})

            return StreamingResponse(_not_found(), media_type="text/event-stream")

        selected_instance, chosen_model = parse_model_selection(model or conv.model)
        msgs = await db.list_chat_messages(conversation_id)
        last_user = next((m for m in reversed(msgs) if m.role == "user"), None)
        if last_user is None:

            async def _no_user() -> AsyncIterator[bytes]:
                yield format_sse_event(
                    "error", {"message": "No user message to regenerate."}
                )

            return StreamingResponse(_no_user(), media_type="text/event-stream")

        await db.delete_chat_messages_from(
            conversation_id, last_user.id, inclusive=False
        )
        if conv.summary_through_message_id >= last_user.id:
            updated_conv = await db.update_conversation(
                conversation_id, summary="", summary_through_message_id=0
            )
            if updated_conv is not None:
                conv = updated_conv

        return await _stream_existing_turn(
            request,
            conv=conv,
            selected_instance=selected_instance,
            chosen_model=chosen_model,
            system_prompt=system_prompt or conv.system_prompt,
            temperature=temperature,
            keep_awake=keep_awake,
            mcp_servers=mcp_servers,
            builtin_tools=builtin_tools,
            fast_write_finish=_is_form_flag_enabled(fast_write_finish),
        )

    @router.post("/chat/{conversation_id}/messages/{message_id}/edit")
    async def chat_edit_message(
        request: Request,
        conversation_id: int,
        message_id: int,
        message: str = Form(""),
        model: str = Form(""),
        system_prompt: str = Form(""),
        temperature: str = Form("0.7"),
        keep_awake: str | None = Form(None),
        mcp_servers: Annotated[list[str] | None, Form()] = None,
        builtin_tools: Annotated[list[str] | None, Form()] = None,
        fast_write_finish: str | None = Form(None),
    ) -> StreamingResponse:
        user_text = message.strip()
        if not user_text:

            async def _empty() -> AsyncIterator[bytes]:
                yield format_sse_event("error", {"message": "Message cannot be empty."})

            return StreamingResponse(_empty(), media_type="text/event-stream")

        conv = await db.get_conversation(conversation_id)
        msg = await db.get_chat_message(message_id)
        if (
            conv is None
            or msg is None
            or msg.conversation_id != conversation_id
            or msg.role != "user"
        ):

            async def _missing() -> AsyncIterator[bytes]:
                yield format_sse_event("error", {"message": "User message not found."})

            return StreamingResponse(_missing(), media_type="text/event-stream")

        selected_instance, chosen_model = parse_model_selection(model or conv.model)
        await db.update_chat_message(
            message_id,
            content=user_text,
            model=chosen_model or msg.model,
        )
        await db.delete_chat_messages_from(conversation_id, message_id, inclusive=False)
        if conv.summary_through_message_id >= message_id:
            updated_conv = await db.update_conversation(
                conversation_id, summary="", summary_through_message_id=0
            )
            if updated_conv is not None:
                conv = updated_conv

        return await _stream_existing_turn(
            request,
            conv=conv,
            selected_instance=selected_instance,
            chosen_model=chosen_model,
            system_prompt=system_prompt or conv.system_prompt,
            temperature=temperature,
            keep_awake=keep_awake,
            mcp_servers=mcp_servers,
            builtin_tools=builtin_tools,
            fast_write_finish=_is_form_flag_enabled(fast_write_finish),
        )

    @router.delete(
        "/partials/chat/{conversation_id}/messages/{message_id}",
        response_class=HTMLResponse,
    )
    async def chat_delete_message_partial(
        request: Request,
        conversation_id: int,
        message_id: int,
    ) -> HTMLResponse:
        conv = await db.get_conversation(conversation_id)
        msg = await db.get_chat_message(message_id)
        if msg is not None and msg.conversation_id == conversation_id:
            await chat_manager.stop(message_id, db)
            await db.delete_chat_message(message_id)
            if conv is not None and conv.summary_through_message_id >= message_id:
                await db.update_conversation(
                    conversation_id, summary="", summary_through_message_id=0
                )
        ctx = await build_chat_context(
            db,
            conversation_id,
            mount_path=mount_path,
            status_cache=getattr(request.app.state, "status_cache", None),
            settings=settings,
        )
        ctx["oob"] = True
        return templates.TemplateResponse(
            request=request,
            name="_chat_panel.html",
            context=ctx,
        )

    @router.get("/partials/chat/{conversation_id}/export")
    async def chat_export_conversation(
        conversation_id: int,
        fmt: str = "md",
    ) -> Response:
        conv = await db.get_conversation(conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        messages = await db.list_chat_messages(conversation_id)
        slug = (
            re.sub(r"[^A-Za-z0-9._-]+", "-", conv.title).strip("-") or f"chat-{conv.id}"
        )
        norm_fmt = fmt.strip().lower()
        if norm_fmt == "json":
            payload = {
                "id": conv.id,
                "title": conv.title,
                "model": conv.model,
                "system_prompt": conv.system_prompt,
                "temperature": conv.temperature,
                "summary": conv.summary,
                "created_at": conv.created_at.isoformat(),
                "updated_at": conv.updated_at.isoformat(),
                "messages": [
                    {
                        "id": m.id,
                        "role": m.role,
                        "content": m.content,
                        "reasoning": m.reasoning,
                        "status": m.status,
                        "model": m.model,
                        "node_name": m.node_name,
                        "created_at": m.created_at.isoformat(),
                    }
                    for m in messages
                ],
            }
            return Response(
                content=json.dumps(payload, indent=2),
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{slug}.json"'},
            )

        markdown = format_conversation_markdown(conv, messages, include_reasoning=True)
        return Response(
            content=markdown,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{slug}.md"'},
        )

    @router.get("/chat/stream/{message_id}")
    async def chat_resume_stream(message_id: int) -> StreamingResponse:
        async def _resume() -> AsyncIterator[bytes]:
            msg = await db.get_chat_message(message_id)
            if msg is None:
                yield format_sse_event("error", {"message": "Message not found."})
                return

            sub = chat_manager.subscribe(message_id)
            live_job = sub[0] if sub is not None else None
            initial_content = (
                live_job.content
                if (live_job is not None and len(live_job.content) >= len(msg.content))
                else msg.content
            )
            initial_reasoning = (
                live_job.reasoning
                if (
                    live_job is not None
                    and len(live_job.reasoning) >= len(msg.reasoning)
                )
                else msg.reasoning
            )
            initial_segments = (
                list(live_job.segments)
                if (
                    live_job is not None and len(live_job.segments) >= len(msg.segments)
                )
                else list(msg.segments)
            )
            fallback_status = (
                "Stopped"
                if msg.status == "stopped"
                else ("Error" if msg.status == "failed" else "Ready")
            )
            yield format_sse_event(
                "sync",
                {
                    "id": msg.id,
                    "content": initial_content,
                    "reasoning": initial_reasoning,
                    "segments": initial_segments,
                    "status": msg.status,
                    "status_text": live_job.status_text
                    if live_job is not None
                    else fallback_status,
                },
            )
            if live_job is not None:
                if live_job.sources:
                    yield format_sse_event("sources", {"sources": live_job.sources})
                if live_job.pending_approval:
                    yield format_sse_event("tool_approval", live_job.pending_approval)
            if sub is None:
                if msg.status == "failed":
                    yield format_sse_event(
                        "error", {"message": msg.content or "Chat request failed"}
                    )
                else:
                    done_data: dict[str, Any] = {
                        "node_name": msg.node_name,
                        "stopped": msg.status == "stopped",
                    }
                    if live_job is not None and live_job.metrics_text:
                        done_data["metrics_text"] = live_job.metrics_text
                    yield format_sse_event("done", done_data)
                return

            job, queue = sub
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    evt_name, evt_data = item
                    yield format_sse_event(evt_name, evt_data)
            finally:
                job.subscribers.discard(queue)

        return StreamingResponse(
            _resume(),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    @router.post("/chat/stop/{message_id}")
    async def chat_stop_generation(message_id: int) -> dict[str, bool]:
        stopped = await chat_manager.stop(message_id, db)
        return {"stopped": stopped}

    @router.post("/chat/conversations/{conversation_id}/stop")
    async def chat_stop_conversation(conversation_id: int) -> dict[str, bool]:
        """Stop any running or orphaned streaming turns in a conversation."""
        stopped = await chat_manager.stop_conversation(conversation_id, db)
        return {"stopped": stopped}

    @router.post("/chat/tool-approval/{approval_id}")
    async def chat_tool_approval(
        approval_id: str,
        decision: str = Form("deny"),
        feedback: str = Form(""),
        whitelist: str = Form(""),
        always_allow: str = Form(""),
        whitelist_pattern: str = Form(""),
        whitelist_patterns: str = Form(""),
    ) -> dict[str, Any]:
        """Approve, deny, or send revision feedback for a pending tool call (with optional always-allow)."""
        clean_feedback = feedback.strip()[:2000]
        approved = decision.strip().lower() == "approve"
        entry = chat_manager.get_approval(approval_id)
        if entry is None:
            raise HTTPException(
                status_code=404, detail="Tool approval request not found"
            )
        whitelisted_pattern = ""
        whitelisted_patterns_list: list[str] = []
        wants_whitelist = (
            _is_form_flag_enabled(whitelist)
            or _is_form_flag_enabled(always_allow)
            or bool(whitelist_pattern.strip())
            or bool(whitelist_patterns.strip())
        )
        if approved and wants_whitelist and entry.tool_name == "run_command":
            from llm_proxy.ui.policy_engine import normalize_whitelist_pattern

            raw_patterns: list[str] = []
            if whitelist_patterns.strip():
                try:
                    parsed = json.loads(whitelist_patterns)
                except ValueError as exc:
                    raise HTTPException(
                        status_code=400, detail="Invalid whitelist_patterns JSON"
                    ) from exc
                if not isinstance(parsed, list) or not parsed:
                    raise HTTPException(
                        status_code=400,
                        detail="whitelist_patterns must be a non-empty JSON array",
                    )
                raw_patterns = [str(item) for item in parsed if str(item).strip()]
            else:
                raw_cmd = whitelist_pattern.strip() or str(
                    entry.arguments.get("command") or ""
                )
                raw_patterns = [raw_cmd]

            try:
                for raw_pat in raw_patterns:
                    norm = normalize_whitelist_pattern(raw_pat)
                    if norm not in whitelisted_patterns_list:
                        whitelisted_patterns_list.append(norm)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            whitelisted_pattern = ", ".join(whitelisted_patterns_list)

            conv_id = chat_manager.get_approval_conversation_id(approval_id)
            if conv_id is not None:
                for pat in whitelisted_patterns_list:
                    chat_manager.add_always_allow_command(conv_id, pat)
            if entry.workspace_id is not None and hasattr(db, "get_workspace"):
                ws_rec = await db.get_workspace(entry.workspace_id)  # type: ignore[attr-defined]
                if ws_rec is not None:
                    updated_wl = list(ws_rec.command_whitelist)
                    for pat in whitelisted_patterns_list:
                        if pat not in updated_wl:
                            updated_wl.append(pat)
                    await db.update_workspace(  # type: ignore[attr-defined]
                        entry.workspace_id,
                        command_whitelist=updated_wl,
                    )
        resolved = chat_manager.resolve_approval(
            approval_id,
            approved=approved,
            feedback=clean_feedback,
        )
        if not resolved:
            raise HTTPException(
                status_code=404, detail="Tool approval request not found"
            )
        return {
            "ok": True,
            "approved": approved,
            "feedback": clean_feedback,
            "whitelisted_pattern": whitelisted_pattern,
            "whitelisted_patterns": whitelisted_patterns_list,
        }

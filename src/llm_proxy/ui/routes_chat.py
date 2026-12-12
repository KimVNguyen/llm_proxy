"""HTMX Chat UI routes, persistent background turns, and SSE stream relay."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from llm_proxy.catalog import build_model_catalog, parse_model_selection
from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.ui.chat_runner import ChatTurnRunner
from llm_proxy.ui.chat_service import ChatStreamJob, ChatStreamManager
from llm_proxy.ui.sidebar import build_sidebar_context
from llm_proxy.upstream import format_sse_event


async def build_chat_context(
    db: DatabaseProtocol,
    self_conv_id: int | None = None,
    *,
    mount_path: str,
    chat_limit: int = 50,
    chat_query: str = "",
    status_cache: Any = None,
) -> dict[str, Any]:
    """Assemble Chat panel template context with model options and conversation history."""
    instances, sidebar_ctx = await asyncio.gather(
        db.list_instances(),
        build_sidebar_context(
            db,
            chat_limit=chat_limit,
            chat_query=chat_query,
        ),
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

    messages = await db.list_chat_messages(active_conv.id) if active_conv is not None else []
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
        "mcp_servers": [s for s in await db.list_mcp_servers() if s.enabled and s.cached_tools],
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
        limit: int = 50,
        q: str = "",
    ) -> HTMLResponse:
        sidebar_ctx = await build_sidebar_context(
            db,
            chat_limit=limit,
            chat_query=q,
        )
        conversations = sidebar_ctx["conversations"]
        active_notebook = (
            await db.get_notebook(active_notebook_id)
            if active_notebook_id is not None
            else None
        )
        active_conv = None
        if active_notebook is None:
            active_conv = (
                await db.get_conversation(active_id)
                if active_id is not None
                else (conversations[0] if conversations else None)
            )
        sidebar_ctx["active_conversation"] = active_conv
        sidebar_ctx["active_notebook"] = active_notebook
        return templates.TemplateResponse(
            request=request,
            name="_sidebar_chats.html",
            context={
                "mount_path": mount_path,
                "active_tab": "notebooks" if active_notebook is not None else "chat",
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
        stored_model = f"{selected_inst}::{clean_model}" if (selected_inst and clean_model) else clean_model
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
        sidebar_ctx = await build_sidebar_context(db, active_conversation=active_conv)
        return templates.TemplateResponse(
            request=request,
            name="_sidebar_chats.html",
            context={
                "mount_path": mount_path,
                "active_tab": "chat",
                **sidebar_ctx,
                "oob": False,
            },
        )

    @router.delete("/partials/chat/{conversation_id}", response_class=HTMLResponse)
    async def delete_chat_partial(
        request: Request,
        conversation_id: int,
    ) -> HTMLResponse:
        await db.delete_conversation(conversation_id)
        ctx = await build_chat_context(
            db,
            mount_path=mount_path,
            status_cache=getattr(request.app.state, "status_cache", None),
        )
        ctx["oob"] = True
        return templates.TemplateResponse(
            request=request,
            name="_chat_panel.html",
            context=ctx,
        )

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
        notebook_id: Annotated[str, Form()] = "",
    ) -> StreamingResponse:
        user_text = message.strip()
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
            if not user_text:
                yield format_sse_event("error", {"message": "Message cannot be empty."})
                return

            parsed_notebook_id = int(notebook_id.strip()) if notebook_id.strip().isdigit() else None

            conv = None
            if conversation_id.strip().isdigit():
                conv = await db.get_conversation(int(conversation_id.strip()))
            if conv is None:
                auto_title = user_text[:48] + ("…" if len(user_text) > 48 else "")
                conv = await db.create_conversation(
                    title=auto_title,
                    model=stored_conv_model,
                    system_prompt=system_prompt,
                    temperature=temp_val,
                    notebook_id=parsed_notebook_id,
                )
            else:
                updated_title = (
                    user_text[:48] + ("…" if len(user_text) > 48 else "")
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
                    yield format_sse_event("error", {"message": "Conversation not found."})
                    return

            yield format_sse_event(
                "conversation",
                {"id": conv.id, "title": conv.title, "assistant_id": 0},
            )
            await db.add_chat_message(
                conv.id,
                role="user",
                content=user_text,
                model=chosen_model,
            )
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

            conv_notebook_id = conv.notebook_id if conv.notebook_id is not None else parsed_notebook_id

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
                    temperature=temp_val,
                    keep_awake=keep_awake is not None,
                    mcp_servers=mcp_servers,
                    notebook_id=conv_notebook_id,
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

        return StreamingResponse(_event_stream(), media_type="text/event-stream")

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
    ) -> StreamingResponse:
        """Create a fresh assistant message for an existing conversation and stream SSE."""
        try:
            temp_val = max(0.0, min(2.0, float(temperature)))
        except ValueError:
            temp_val = 0.7

        async def _stream() -> AsyncIterator[bytes]:
            yield format_sse_event(
                "conversation",
                {"id": conv.id, "title": conv.title, "assistant_id": 0},
            )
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
                    temperature=temp_val,
                    keep_awake=keep_awake is not None,
                    mcp_servers=mcp_servers,
                    notebook_id=conv.notebook_id,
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

        return StreamingResponse(_stream(), media_type="text/event-stream")

    @router.post("/chat/{conversation_id}/regenerate")
    async def chat_regenerate(
        request: Request,
        conversation_id: int,
        model: str = Form(""),
        system_prompt: str = Form(""),
        temperature: str = Form("0.7"),
        keep_awake: str | None = Form(None),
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
                yield format_sse_event("error", {"message": "No user message to regenerate."})

            return StreamingResponse(_no_user(), media_type="text/event-stream")

        await db.delete_chat_messages_from(conversation_id, last_user.id, inclusive=False)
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
    ) -> StreamingResponse:
        user_text = message.strip()
        if not user_text:
            async def _empty() -> AsyncIterator[bytes]:
                yield format_sse_event("error", {"message": "Message cannot be empty."})

            return StreamingResponse(_empty(), media_type="text/event-stream")

        conv = await db.get_conversation(conversation_id)
        msg = await db.get_chat_message(message_id)
        if conv is None or msg is None or msg.conversation_id != conversation_id or msg.role != "user":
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
        )

    @router.delete("/partials/chat/{conversation_id}/messages/{message_id}", response_class=HTMLResponse)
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
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", conv.title).strip("-") or f"chat-{conv.id}"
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

        lines = [f"# {conv.title}", ""]
        if conv.model:
            lines.append(f"- **Model:** `{conv.model}`")
        lines.append(f"- **Temperature:** {conv.temperature}")
        if conv.system_prompt.strip():
            lines.extend(["", "## System Prompt", "", conv.system_prompt.strip()])
        for m in messages:
            role_label = "User" if m.role == "user" else "Assistant"
            meta = f" ({m.model})" if m.model and m.role == "assistant" else ""
            lines.extend(["", f"## {role_label}{meta}", ""])
            if m.reasoning.strip():
                lines.extend(
                    [
                        "<details>",
                        "<summary>Reasoning</summary>",
                        "",
                        m.reasoning.strip(),
                        "",
                        "</details>",
                        "",
                    ]
                )
            lines.append(m.content)
        return Response(
            content="\n".join(lines) + "\n",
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
                if (live_job is not None and len(live_job.reasoning) >= len(msg.reasoning))
                else msg.reasoning
            )
            yield format_sse_event(
                "sync",
                {
                    "id": msg.id,
                    "content": initial_content,
                    "reasoning": initial_reasoning,
                    "status": msg.status,
                    "status_text": live_job.status_text if live_job is not None else "Ready",
                },
            )
            if sub is None:
                yield format_sse_event("done", {"node_name": msg.node_name})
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

        return StreamingResponse(_resume(), media_type="text/event-stream")

    @router.post("/chat/stop/{message_id}")
    async def chat_stop_generation(message_id: int) -> dict[str, bool]:
        stopped = await chat_manager.stop(message_id, db)
        return {"stopped": stopped}

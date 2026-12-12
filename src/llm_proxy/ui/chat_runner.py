"""Persistent background chat turn runner extracted from routes_chat."""

import asyncio
import codecs
import logging
import time
from contextlib import AsyncExitStack
from typing import Any

import httpx

from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.dispatch import acquire_and_prepare_upstream
from llm_proxy.memory_rag import select_memory_context
from llm_proxy.models import (
    ChatMessage,
    InstanceRecord,
    LLMProxyError,
    NodeBootTimeoutError,
    NodeRecord,
    QueueFullError,
    RequestRecord,
    public_error_message,
    sanitize_error_text,
)
from llm_proxy.net import build_upstream_client
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.routes.openai_proxy import SSEStreamAccumulator
from llm_proxy.ui.chat_service import (
    ChatStreamJob,
    ChatStreamManager,
    _summarize_dropped_turns,
    select_context_window,
)
from llm_proxy.ui.mcp_tools import (
    ToolCallAccumulator,
    build_openai_tools_for_servers,
    execute_tool_calls,
)
from llm_proxy.upstream import UpstreamTarget, parse_sse_data_line

logger = logging.getLogger(__name__)


class ChatTurnRunner:
    """Executes one persistent background chat turn (wake, compact, stream, persist)."""

    def __init__(
        self,
        *,
        db: DatabaseProtocol,
        power_manager: PowerManagerProtocol,
        chat_manager: ChatStreamManager,
        settings: Settings,
        selector: NodeSelector,
        app_state: Any,
        http_client: httpx.AsyncClient | None,
    ) -> None:
        self.db = db
        self.power_manager = power_manager
        self.chat_manager = chat_manager
        self.settings = settings
        self.selector = selector
        self.app_state = app_state
        self.http_client = http_client

    async def run(
        self,
        job: ChatStreamJob,
        *,
        conv_id: int,
        conv_summary: str,
        conv_summary_through: int,
        assistant_msg: ChatMessage,
        selected_instance: str | None,
        chosen_model: str,
        system_prompt: str,
        temperature: float,
        keep_awake: bool,
        mcp_servers: list[str] | None = None,
        memory_collections: list[str] | None = None,
    ) -> None:
        """Execute target selection, wake, context compaction, streaming, and DB finalization."""
        stack = AsyncExitStack()
        req_record: RequestRecord | None = None
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        acc = SSEStreamAccumulator(max_bytes=self.settings.stream_capture_max_bytes)
        node_name_used = ""
        last_flush = time.monotonic()

        async def _flush_partial(force: bool = False) -> None:
            nonlocal last_flush
            now_t = time.monotonic()
            if not force and (now_t - last_flush) < 0.35:
                return
            last_flush = now_t
            await self.db.update_chat_message(
                assistant_msg.id,
                content="".join(content_parts),
                reasoning="".join(reasoning_parts),
                node_name=node_name_used,
            )

        try:
            try:
                node, instance = await self.selector.select_target(
                    requested_instance=selected_instance,
                    model=chosen_model or None,
                )
            except LLMProxyError as exc:
                client_err = public_error_message(exc)
                await self.db.update_chat_message(
                    assistant_msg.id,
                    content=f"Error: {client_err}",
                    status="failed",
                )
                self.chat_manager.publish(job, "error", {"message": client_err})
                return

            node_name_used = node.node_name
            try:
                prepared = await acquire_and_prepare_upstream(
                    stack,
                    db=self.db,
                    power_manager=self.power_manager,
                    node=node,
                    instance=instance,
                    path="/v1/chat/completions",
                    model=chosen_model,
                    lease_owner="proxy",
                    app_state=self.app_state,
                    use_memory_queue=True,
                    on_waking=lambda n: self.chat_manager.publish(
                        job,
                        "status",
                        {
                            "text": f"Waking {n.node_name}…",
                            "node_name": n.node_name,
                            "state": "waking",
                        },
                    ),
                )
            except QueueFullError as exc:
                client_err = public_error_message(exc)
                await self.db.update_chat_message(
                    assistant_msg.id,
                    content=f"Error: {client_err}",
                    status="failed",
                    node_name=node.node_name,
                )
                self.chat_manager.publish(job, "error", {"message": client_err})
                return
            except NodeBootTimeoutError as exc:
                client_err = public_error_message(exc)
                await self.db.update_chat_message(
                    assistant_msg.id,
                    content=f"Error: {client_err}",
                    status="failed",
                    node_name=node.node_name,
                )
                self.chat_manager.publish(job, "error", {"message": client_err})
                return

            self.chat_manager.publish(
                job,
                "status",
                {
                    "text": f"{node.node_name} online",
                    "node_name": node.node_name,
                    "state": "online",
                },
            )
            if keep_awake:
                await self.db.renew_or_acquire_lease(
                    node_name=node.node_name,
                    owner="ui-chat",
                    ttl_seconds=900,
                )

            target = prepared.target
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if target.auth_header:
                headers["Authorization"] = target.auth_header

            owns_client = self.http_client is None
            client = (
                self.http_client
                if self.http_client is not None
                else build_upstream_client(
                    self.settings,
                    timeout=httpx.Timeout(180.0, connect=10.0),
                )
            )
            try:
                api_messages = await self._build_api_messages(
                    client=client,
                    target=target,
                    headers=headers,
                    conv_id=conv_id,
                    assistant_id=assistant_msg.id,
                    conv_summary=conv_summary,
                    conv_summary_through=conv_summary_through,
                    chosen_model=chosen_model,
                    system_prompt=system_prompt,
                    instance=instance,
                    job=job,
                    memory_collections=memory_collections,
                )

                log_payload: dict[str, Any] = {
                    "messages": api_messages,
                    "stream": True,
                    "temperature": temperature,
                }
                if chosen_model:
                    log_payload["model"] = chosen_model

                upstream_payload = dict(log_payload)
                if target.upstream_model:
                    upstream_payload["model"] = target.upstream_model

                openai_tools, tool_registry = (
                    await build_openai_tools_for_servers(self.db, mcp_servers)
                    if mcp_servers
                    else ([], {})
                )
                if openai_tools:
                    upstream_payload["tools"] = openai_tools

                req_record = await self.db.create_request(
                    node_name=node.node_name,
                    instance_name=instance.instance_name if instance else "",
                    path="/v1/chat/completions",
                    model=chosen_model,
                    stream=True,
                    status="running",
                    request_json=(
                        log_payload
                        if self.settings.request_log_store_content
                        else {"redacted": True}
                    ),
                )

                for round_idx in range(self.settings.mcp_max_tool_rounds + 1):
                    tool_acc = ToolCallAccumulator() if openai_tools else None
                    ok = await self._stream_upstream(
                        client=client,
                        target=target,
                        headers=headers,
                        upstream_payload=upstream_payload,
                        req_record=req_record,
                        assistant_msg=assistant_msg,
                        node=node,
                        job=job,
                        content_parts=content_parts,
                        reasoning_parts=reasoning_parts,
                        acc=acc,
                        flush_partial=_flush_partial,
                        tool_acc=tool_acc,
                    )
                    if not ok:
                        return
                    round_calls = tool_acc.finalize() if tool_acc is not None else []
                    if not round_calls or round_idx >= self.settings.mcp_max_tool_rounds:
                        break

                    self.chat_manager.publish(
                        job,
                        "tool_call",
                        {
                            "calls": [
                                {"id": c["id"], "name": c["function"]["name"]}
                                for c in round_calls
                            ]
                        },
                    )
                    tool_messages, traces = await execute_tool_calls(
                        round_calls,
                        tool_registry,
                        http_client=client,
                        settings=self.settings,
                    )
                    self.chat_manager.publish(job, "tool_result", {"results": traces})
                    for tr in traces:
                        reasoning_parts.append(
                            f"\n[tool_call {tr['name']} ({tr['status']})]: {tr['output']}\n"
                        )
                    upstream_payload["messages"] = [
                        *upstream_payload["messages"],
                        {"role": "assistant", "content": None, "tool_calls": round_calls},
                        *tool_messages,
                    ]
            finally:
                if owns_client:
                    await client.aclose()

            assembled_text, summary = acc.finalize()
            final_content = "".join(content_parts) or assembled_text
            final_reasoning = "".join(reasoning_parts)
            await self.db.complete_request(
                req_record.id,
                status="completed",
                assembled_text=(
                    final_content if self.settings.request_log_store_content else None
                ),
                response_json=summary if self.settings.request_log_store_content else None,
            )
            await self.db.update_chat_message(
                assistant_msg.id,
                content=final_content,
                reasoning=final_reasoning,
                status="completed",
                node_name=node.node_name,
            )
            self.chat_manager.publish(job, "done", {"node_name": node.node_name})
            self.chat_manager.publish(
                job,
                "status",
                {"text": "Ready", "node_name": node.node_name, "state": "ready"},
            )
        except asyncio.CancelledError:
            partial_content = "".join(content_parts)
            partial_reasoning = "".join(reasoning_parts)
            if req_record is not None:
                await self.db.complete_request(
                    req_record.id,
                    status="failed",
                    assembled_text=partial_content,
                    error="Stopped by user",
                )
            await self.db.update_chat_message(
                assistant_msg.id,
                content=partial_content,
                reasoning=partial_reasoning,
                status="stopped",
                node_name=node_name_used,
            )
            self.chat_manager.publish(job, "status", {"text": "Stopped"})
            self.chat_manager.publish(job, "done", {"stopped": True})
        except (httpx.HTTPError, LLMProxyError, ValueError, RuntimeError, OSError) as exc:
            logger.warning(
                "Chat turn failed (conv=%s, msg=%s): %s", conv_id, assistant_msg.id, exc
            )
            clean_err = sanitize_error_text(str(exc))
            client_err = public_error_message(
                exc, fallback="Chat request failed; check server logs."
            )
            if req_record is not None:
                await self.db.complete_request(req_record.id, status="failed", error=clean_err)
            await self.db.update_chat_message(
                assistant_msg.id,
                content="".join(content_parts) or f"Error: {client_err}",
                reasoning="".join(reasoning_parts),
                status="failed",
                node_name=node_name_used,
            )
            self.chat_manager.publish(job, "error", {"message": client_err})
        finally:
            await stack.aclose()

    async def _build_api_messages(
        self,
        *,
        client: httpx.AsyncClient,
        target: UpstreamTarget,
        headers: dict[str, str],
        conv_id: int,
        assistant_id: int,
        conv_summary: str,
        conv_summary_through: int,
        chosen_model: str,
        system_prompt: str,
        instance: InstanceRecord | None,
        job: ChatStreamJob,
        memory_collections: list[str] | None = None,
    ) -> list[dict[str, str]]:
        context_length = (
            instance.model_context_lengths.get(chosen_model, 8192)
            if instance is not None and chosen_model
            else 8192
        )
        all_msgs = await self.db.list_chat_messages(conv_id)
        history = [
            m
            for m in all_msgs
            if m.id != assistant_id
            and not (m.role == "assistant" and (m.status != "completed" or not m.content.strip()))
        ]
        active_summary = conv_summary
        dropped, kept = select_context_window(
            history,
            system_prompt=system_prompt,
            summary=active_summary,
            context_length=context_length,
        )
        unsummarized = [m for m in dropped if m.id > conv_summary_through]
        if unsummarized:
            self.chat_manager.publish(
                job,
                "status",
                {"text": f"Compacting context ({len(unsummarized)} turns)…"},
            )
            new_summary = await _summarize_dropped_turns(
                client=client,
                target_url=target.target_url,
                headers=headers,
                model=target.upstream_model,
                previous_summary=active_summary,
                dropped_messages=unsummarized,
                context_length=context_length,
            )
            if new_summary:
                active_summary = new_summary
                await self.db.update_conversation(
                    conv_id,
                    summary=active_summary,
                    summary_through_message_id=unsummarized[-1].id,
                )
                _, kept = select_context_window(
                    history,
                    system_prompt=system_prompt,
                    summary=active_summary,
                    context_length=context_length,
                )

        api_messages: list[dict[str, str]] = []
        if system_prompt.strip():
            api_messages.append({"role": "system", "content": system_prompt.strip()})
        if memory_collections:
            latest_query = next(
                (m.content for m in reversed(history) if m.role == "user"),
                "",
            )
            memory_entries = await select_memory_context(
                db=self.db,
                collection_names=memory_collections,
                query=latest_query,
                settings=self.settings,
                http_client=client,
            )
            if memory_entries:
                formatted_mem = "\n\n".join(
                    f"### {m.title}\n{m.content}" for m in memory_entries
                )
                api_messages.append(
                    {
                        "role": "system",
                        "content": f"Relevant Persistent Memory:\n{formatted_mem}",
                    }
                )
        if active_summary.strip():
            api_messages.append(
                {
                    "role": "system",
                    "content": f"Earlier conversation summary:\n{active_summary.strip()}",
                }
            )
        for msg in kept:
            api_messages.append({"role": msg.role, "content": msg.content})
        return api_messages

    async def _stream_upstream(
        self,
        *,
        client: httpx.AsyncClient,
        target: UpstreamTarget,
        headers: dict[str, str],
        upstream_payload: dict[str, Any],
        req_record: RequestRecord,
        assistant_msg: ChatMessage,
        node: NodeRecord,
        job: ChatStreamJob,
        content_parts: list[str],
        reasoning_parts: list[str],
        acc: SSEStreamAccumulator,
        flush_partial: Any,
        tool_acc: ToolCallAccumulator | None = None,
    ) -> bool:
        self.chat_manager.publish(
            job,
            "status",
            {
                "text": f"Streaming ({node.node_name})…",
                "node_name": node.node_name,
                "state": "streaming",
            },
        )

        async def _process_sse_line(line: str) -> None:
            evt = parse_sse_data_line(line)
            choices = evt.get("choices") if evt is not None else None
            if not isinstance(choices, list) or not choices:
                return
            delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
            if not isinstance(delta, dict):
                return
            text_piece = delta.get("content")
            reason_piece = delta.get("reasoning_content")
            out_delta: dict[str, str] = {}
            if isinstance(text_piece, str) and text_piece:
                content_parts.append(text_piece)
                out_delta["content"] = text_piece
            if isinstance(reason_piece, str) and reason_piece:
                reasoning_parts.append(reason_piece)
                out_delta["reasoning"] = reason_piece
            if tool_acc is not None and "tool_calls" in delta:
                tool_acc.feed_delta(delta.get("tool_calls"))
            if out_delta:
                self.chat_manager.publish(job, "delta", out_delta)
                await flush_partial()

        async with client.stream(
            "POST",
            target.target_url,
            headers=headers,
            json=upstream_payload,
        ) as upstream_resp:
            if upstream_resp.status_code >= 400:
                err_body = (await upstream_resp.aread()).decode("utf-8", "replace")
                msg = sanitize_error_text(
                    f"Upstream HTTP {upstream_resp.status_code}: {err_body[:300]}"
                )
                await self.db.complete_request(req_record.id, status="failed", error=msg)
                await self.db.update_chat_message(
                    assistant_msg.id,
                    content=msg,
                    status="failed",
                    node_name=node.node_name,
                )
                self.chat_manager.publish(job, "error", {"message": msg})
                return False

            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            line_buf = ""
            async for chunk in upstream_resp.aiter_bytes():
                acc.feed(chunk)
                line_buf += decoder.decode(chunk, final=False)
                while "\n" in line_buf:
                    line, line_buf = line_buf.split("\n", 1)
                    await _process_sse_line(line)
            line_buf += decoder.decode(b"", final=True)
            if line_buf.strip():
                await _process_sse_line(line_buf)
            return True

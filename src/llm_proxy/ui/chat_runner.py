"""Persistent background chat turn runner extracted from routes_chat."""

import asyncio
import codecs
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Literal

import httpx

from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.dispatch import acquire_and_prepare_upstream, acquire_execution_slot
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
from llm_proxy.notebooks_rag import (
    select_notebook_prompt_context,
)
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol
from llm_proxy.routes.openai_proxy import SSEStreamAccumulator
from llm_proxy.sandbox.git_checkpoints import create_checkpoint
from llm_proxy.ui.agent_engine import (
    AgentLoopGuard,
    PlanState,
    StreamRepetitionDetector,
    filter_tools_for_mode,
)
from llm_proxy.ui.builtin_tools import (
    build_openai_builtin_tools,
    parse_optional_bool,
    parse_optional_int,
    prepare_file_patch,
    preview_file_patch,
    preview_file_write,
    preview_notebook_source_patch,
)
from llm_proxy.ui.chat_attachments import (
    build_user_openai_content,
    model_supports_vision,
)
from llm_proxy.ui.chat_runner_helpers import (
    _CONTEXT_LIMIT_RE,
    _TERMINAL_WRITE_TOOLS,
    ThinkTagSplitter,
    _compact_completed_tool_calls,
    _compact_mid_turn_messages,
    _compact_tool_args_dict,
    _format_turn_metrics,
    _parse_exceeded_context_size,
    sort_openai_tools,
)
from llm_proxy.ui.chat_service import (
    ChatStreamJob,
    ChatStreamManager,
    _summarize_dropped_turns,
    estimate_tokens,
    select_context_window,
)
from llm_proxy.ui.mcp_tools import (
    ToolCallAccumulator,
    build_openai_tools_for_servers,
    execute_tool_calls,
    parse_inline_tool_calls,
)
from llm_proxy.ui.notebook_tools import (
    prepare_notebook_source_diff_meta,
    prepare_notebook_source_patch_with_meta,
)
from llm_proxy.ui.prompt_builder import (
    AgentMode,
    build_coding_agent_system_prompt,
    load_workspace_instructions,
)
from llm_proxy.ui.prompt_guard import SessionTaintTracker
from llm_proxy.upstream import (
    UpstreamTarget,
    parse_sse_data_line,
    resolve_upstream_target,
)

logger = logging.getLogger(__name__)


def _normalize_messages_for_chat_template(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Coalesce consecutive same-role turns and non-leading system blocks for strict Jinja templates.

    Strict llama.cpp Jinja chat templates (Gemma, Qwen, Mistral) raise HTTP 400 if
    a system message appears mid-conversation or if user/assistant turns do not
    strictly alternate after the leading system message(s).
    """
    leading_systems: list[dict[str, Any]] = []
    extra_system_parts: list[str] = []
    turns: list[dict[str, Any]] = []

    for msg in messages:
        role = str(msg.get("role") or "")
        content = msg.get("content")
        if role == "system":
            if not turns:
                if isinstance(content, str) and content.strip():
                    leading_systems.append({"role": "system", "content": content.strip()})
            elif isinstance(content, str) and content.strip():
                extra_system_parts.append(content.strip())
            continue

        if not turns and role == "assistant" and not msg.get("tool_calls"):
            continue

        if (
            turns
            and role in {"user", "assistant"}
            and turns[-1].get("role") == role
            and not turns[-1].get("tool_calls")
            and not msg.get("tool_calls")
            and isinstance(turns[-1].get("content"), str)
            and isinstance(content, str)
        ):
            prev_text = turns[-1]["content"].strip()
            curr_text = content.strip()
            if curr_text and curr_text != prev_text:
                turns[-1] = {
                    **turns[-1],
                    "content": (
                        f"{prev_text}\n\n{curr_text}" if prev_text else curr_text
                    ),
                }
            continue

        turns.append(dict(msg))

    if extra_system_parts:
        extra_block = "\n\n".join(extra_system_parts)
        if leading_systems:
            leading_systems[-1] = {
                "role": "system",
                "content": f"{leading_systems[-1]['content']}\n\n{extra_block}",
            }
        else:
            leading_systems.append({"role": "system", "content": extra_block})

    return [*leading_systems, *turns]


__all__ = [
    "_CONTEXT_LIMIT_RE",
    "_TERMINAL_WRITE_TOOLS",
    "ChatTurnRunner",
    "_compact_completed_tool_calls",
    "_compact_tool_args_dict",
    "_format_turn_metrics",
    "_parse_exceeded_context_size",
]


_MUTATING_WORKSPACE_TOOLS = frozenset(
    {"write_file", "patch_file", "delete_file", "move_file", "run_command"}
)

_WORKSPACE_AGENT_SYSTEM_PROMPT = (
    "You are a coding agent operating inside an active project workspace with file and shell tools "
    "(read_file, write_file, patch_file, delete_file, move_file, run_command). "
    "Always invoke tools to inspect files, edit code, or install packages (e.g. `uv add <package>`). "
    "Never claim to have installed a package, edited a file, or run a command unless you actually "
    "invoked the corresponding tool in this turn and observed its output."
)

_UNGROUNDED_ACTION_RE = re.compile(
    r"(?i)(?:\b(?:"
    r"is now installed|successfully installed|added .+ to pyproject\.toml|"
    r"pyproject\.toml`? now lists|updated pyproject\.toml|"
    r"created (?:the )?file|deleted (?:the )?file|patched \S+"
    r")\b|\bnow lists:)"
)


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
        builtin_tools: list[str] | None = None,
        actor: str = "ui",
        notebook_id: int | None = None,
        active_source_id: int | None = None,
        workspace_id: int | None = None,
        workspace_root: str | None = None,
        fast_write_finish: bool = False,
        agent_mode: str = "build",
    ) -> None:
        """Execute target selection, wake, context compaction, streaming, and DB finalization."""
        effective_ws_root = (
            workspace_root.strip()
            if workspace_root and workspace_root.strip()
            else self.settings.agent_workspace_root
        )
        raw_mode = agent_mode.strip().lower()
        resolved_mode: AgentMode = (
            raw_mode if raw_mode in ("plan", "build", "ask") else "build"  # type: ignore[assignment]
        )
        turn_nonce = secrets.token_hex(12)
        effective_system_prompt = system_prompt
        if workspace_id is not None:
            ws_instructions = ""
            if effective_ws_root:
                ws_dir = Path(effective_ws_root)
                if ws_dir.is_dir():
                    ws_instructions = load_workspace_instructions(ws_dir)
            coding_prompt, turn_nonce = build_coding_agent_system_prompt(
                mode=resolved_mode,
                workspace_instructions=ws_instructions,
                user_system_prompt=system_prompt,
                nonce=turn_nonce,
            )
            effective_system_prompt = f"{_WORKSPACE_AGENT_SYSTEM_PROMPT}\n\n{coding_prompt}"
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
                segments=list(job.segments),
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
                    acquire_slot=False,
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
            except (QueueFullError, NodeBootTimeoutError) as exc:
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
                    timeout=httpx.Timeout(
                        self.settings.upstream_read_timeout_seconds, connect=10.0
                    ),
                )
            )
            web_client = (
                httpx.AsyncClient(
                    timeout=httpx.Timeout(20.0, connect=10.0),
                    follow_redirects=False,
                )
                if owns_client
                else client
            )
            try:
                mcp_tool_schemas, tool_registry = (
                    await build_openai_tools_for_servers(self.db, mcp_servers)
                    if mcp_servers
                    else ([], {})
                )
                # Reserve a conservative schema budget before building prompt context.
                est_tool_tokens = (
                    estimate_tokens(json.dumps(mcp_tool_schemas))
                    if mcp_tool_schemas
                    else 0
                )
                if notebook_id is not None or builtin_tools:
                    est_tool_tokens += 1500

                upstream_payload: dict[str, Any] = {}
                builtin_handlers: dict[str, Any] = {}
                openai_tools: list[dict[str, Any]] = list(mcp_tool_schemas)
                retried_tool_json = False
                retried_context = False
                round_perfs: list[dict[str, Any]] = []
                max_tool_rounds = (
                    self.settings.agent_max_tool_rounds
                    if builtin_tools
                    else self.settings.mcp_max_tool_rounds
                )
                taint_tracker = SessionTaintTracker()
                plan_state = PlanState() if builtin_tools else None
                loop_guard = AgentLoopGuard(max_rounds=max_tool_rounds)
                for round_idx in range(max_tool_rounds + 1):
                    # Hold NodeQueue and DB execution slot only across active LLM inference,
                    # releasing them during tool execution and human approval waits.
                    try:
                        async with acquire_execution_slot(
                            db=self.db,
                            node=node,
                            instance=instance,
                            app_state=self.app_state,
                            use_memory_queue=True,
                        ):
                            if round_idx == 0:
                                (
                                    api_messages,
                                    full_sources_loaded,
                                ) = await self._build_api_messages(
                                    client=client,
                                    target=target,
                                    headers=headers,
                                    conv_id=conv_id,
                                    assistant_id=assistant_msg.id,
                                    conv_summary=conv_summary,
                                    conv_summary_through=conv_summary_through,
                                    chosen_model=chosen_model,
                                    system_prompt=effective_system_prompt,
                                    instance=instance,
                                    job=job,
                                    notebook_id=notebook_id,
                                    active_source_id=active_source_id,
                                    reserved_tokens=est_tool_tokens,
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

                                builtin_schemas, builtin_handlers = (
                                    build_openai_builtin_tools(
                                        builtin_tools,
                                        settings=self.settings,
                                        db=self.db,
                                        http_client=client,
                                        actor=actor,
                                        notebook_id=notebook_id,
                                        conversation_id=conv_id,
                                        exclude_message_id=assistant_msg.id,
                                        full_notebook_sources_loaded=full_sources_loaded,
                                        taint_tracker=taint_tracker,
                                        turn_nonce=turn_nonce,
                                        plan_state=plan_state,
                                        workspace_root=effective_ws_root,
                                        web_http_client=web_client,
                                    )
                                )
                                openai_tools = sort_openai_tools(
                                    [*mcp_tool_schemas, *builtin_schemas]
                                )
                                if workspace_id is not None and openai_tools:
                                    openai_tools = filter_tools_for_mode(
                                        openai_tools, resolved_mode
                                    )
                                if openai_tools:
                                    upstream_payload["tools"] = openai_tools

                                req_record = await self.db.create_request(
                                    node_name=node.node_name,
                                    instance_name=instance.instance_name
                                    if instance
                                    else "",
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

                            touched_files: dict[str, dict[str, Any]] = {}
                            turn_checkpoint_created = False
                            any_tool_called = False
                            retried_ungrounded_claim = False
                            while True:
                                tool_acc = (
                                    ToolCallAccumulator() if openai_tools else None
                                )
                                round_content_start = len(content_parts)
                                round_reasoning_start = len(reasoning_parts)
                                exceeded_n_ctx: list[int] = []
                                outcome = await self._stream_upstream(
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
                                    allow_tool_json_retry=bool(openai_tools)
                                    and not retried_tool_json,
                                    allow_context_retry=not retried_context,
                                    context_limit_out=exceeded_n_ctx,
                                    perf_out=round_perfs,
                                )
                                if outcome == "error":
                                    return
                                if outcome == "retry_context" and exceeded_n_ctx:
                                    retried_context = True
                                    parsed_n_ctx = exceeded_n_ctx[0]
                                    context_cap = max(512, int(parsed_n_ctx * 0.85))
                                    self.chat_manager.publish(
                                        job,
                                        "status",
                                        {
                                            "text": f"Compacting context to fit {parsed_n_ctx} tokens…",
                                            "node_name": node.node_name,
                                            "state": "tool",
                                        },
                                    )
                                    actual_tool_tokens = (
                                        estimate_tokens(json.dumps(openai_tools))
                                        if openai_tools
                                        else 0
                                    )
                                    if round_idx == 0:
                                        (
                                            api_messages,
                                            full_sources_loaded,
                                        ) = await self._build_api_messages(
                                            client=client,
                                            target=target,
                                            headers=headers,
                                            conv_id=conv_id,
                                            assistant_id=assistant_msg.id,
                                            conv_summary=conv_summary,
                                            conv_summary_through=conv_summary_through,
                                            chosen_model=chosen_model,
                                            system_prompt=effective_system_prompt,
                                            instance=instance,
                                            job=job,
                                            notebook_id=notebook_id,
                                            max_context_length=context_cap,
                                            reserved_tokens=actual_tool_tokens,
                                        )
                                        builtin_schemas, builtin_handlers = (
                                            build_openai_builtin_tools(
                                                builtin_tools,
                                                settings=self.settings,
                                                db=self.db,
                                                http_client=client,
                                                actor=actor,
                                                notebook_id=notebook_id,
                                                conversation_id=conv_id,
                                                exclude_message_id=assistant_msg.id,
                                                full_notebook_sources_loaded=full_sources_loaded,
                                                taint_tracker=taint_tracker,
                                                turn_nonce=turn_nonce,
                                                plan_state=plan_state,
                                                workspace_root=effective_ws_root,
                                                web_http_client=web_client,
                                            )
                                        )
                                        openai_tools = sort_openai_tools(
                                            [*mcp_tool_schemas, *builtin_schemas]
                                        )
                                        if workspace_id is not None and openai_tools:
                                            openai_tools = filter_tools_for_mode(
                                                openai_tools, resolved_mode
                                            )
                                        upstream_payload["messages"] = api_messages
                                        if openai_tools:
                                            upstream_payload["tools"] = openai_tools
                                        else:
                                            upstream_payload.pop("tools", None)
                                    else:
                                        # Mid-turn overflow: compact earlier tool outputs in place.
                                        upstream_payload["messages"] = (
                                            _compact_mid_turn_messages(
                                                upstream_payload.get("messages", []),
                                                target_tokens=max(
                                                    512, context_cap - actual_tool_tokens
                                                ),
                                            )
                                        )
                                    continue
                                if outcome == "retry_tool_json":
                                    retried_tool_json = True
                                    self.chat_manager.publish(
                                        job,
                                        "status",
                                        {
                                            "text": "Retrying malformed tool call…",
                                            "node_name": node.node_name,
                                            "state": "tool",
                                        },
                                    )
                                    upstream_payload["messages"] = (
                                        _normalize_messages_for_chat_template(
                                            [
                                                *upstream_payload["messages"],
                                                {
                                                    "role": "system",
                                                    "content": (
                                                        "Your previous tool call failed JSON parsing on the server "
                                                        "(likely unescaped quotes or truncated long text). Retry with "
                                                        "compact valid JSON arguments. When saving your previous reply "
                                                        "with save_notebook_note or save_notebook_source, set "
                                                        "use_last_assistant_message=true and omit the content field."
                                                    ),
                                                },
                                            ]
                                        )
                                    )
                                    continue
                                break
                    except QueueFullError as exc:
                        client_err = public_error_message(exc)
                        if req_record is not None:
                            await self.db.complete_request(
                                req_record.id, status="failed", error=client_err
                            )
                        await self.db.update_chat_message(
                            assistant_msg.id,
                            content="".join(content_parts) or f"Error: {client_err}",
                            reasoning="".join(reasoning_parts),
                            status="failed",
                            node_name=node.node_name,
                            segments=list(job.segments),
                        )
                        self.chat_manager.publish(job, "error", {"message": client_err})
                        return
                    round_calls = tool_acc.finalize() if tool_acc is not None else []
                    if not round_calls and openai_tools:
                        round_text = "".join(content_parts[round_content_start:])
                        round_reasoning = "".join(
                            reasoning_parts[round_reasoning_start:]
                        )
                        inline_calls: list[dict[str, Any]] = []
                        cleaned_round_text = round_text
                        cleaned_round_reasoning = round_reasoning
                        if "<tool_call" in round_text:
                            cleaned_round_text, text_calls = parse_inline_tool_calls(
                                round_text
                            )
                            inline_calls.extend(text_calls)
                        if "<tool_call" in round_reasoning:
                            (
                                cleaned_round_reasoning,
                                reason_calls,
                            ) = parse_inline_tool_calls(round_reasoning)
                            inline_calls.extend(reason_calls)
                        if inline_calls:
                            if "<tool_call" in round_text:
                                content_parts[round_content_start:] = (
                                    [cleaned_round_text]
                                    if cleaned_round_text
                                    else []
                                )
                            if "<tool_call" in round_reasoning:
                                reasoning_parts[round_reasoning_start:] = (
                                    [cleaned_round_reasoning]
                                    if cleaned_round_reasoning
                                    else []
                                )
                            cleaned_segments: list[dict[str, Any]] = []
                            for seg in job.segments:
                                if seg.get("type") in {
                                    "content",
                                    "thinking",
                                } and "<tool_call" in str(seg.get("text") or ""):
                                    seg_cleaned, _ = parse_inline_tool_calls(
                                        str(seg.get("text") or "")
                                    )
                                    if seg_cleaned:
                                        cleaned_segments.append(
                                            {**seg, "text": seg_cleaned}
                                        )
                                else:
                                    cleaned_segments.append(seg)
                            job.segments = cleaned_segments
                            self.chat_manager.publish(
                                job,
                                "replay_segments",
                                {
                                    "segments": list(job.segments),
                                    "content": "".join(content_parts),
                                    "reasoning": "".join(reasoning_parts),
                                },
                            )
                            for idx, rc in enumerate(inline_calls):
                                rc["id"] = f"call_inline_{round_idx}_{idx}"
                            round_calls = inline_calls
                    if not round_calls:
                        claim_text = "".join(content_parts)
                        if (
                            workspace_id is not None
                            and openai_tools
                            and not any_tool_called
                            and not retried_ungrounded_claim
                            and _UNGROUNDED_ACTION_RE.search(claim_text)
                        ):
                            retried_ungrounded_claim = True
                            content_parts.clear()
                            job.segments = [
                                s for s in job.segments if s.get("type") != "content"
                            ]
                            self.chat_manager.publish(
                                job,
                                "replay_segments",
                                {
                                    "segments": list(job.segments),
                                    "content": "",
                                    "reasoning": "".join(reasoning_parts),
                                },
                            )
                            self.chat_manager.publish(
                                job,
                                "status",
                                {
                                    "text": "Verifying tool execution…",
                                    "node_name": node.node_name,
                                    "state": "tool",
                                },
                            )
                            upstream_payload["messages"] = (
                                _normalize_messages_for_chat_template(
                                    [
                                        *upstream_payload["messages"],
                                        {
                                            "role": "system",
                                            "content": (
                                                "You claimed to have installed packages or modified files without "
                                                "calling any tool in this turn. Do not fabricate outputs. Invoke the "
                                                "appropriate tool now (e.g. run_command, patch_file, write_file, "
                                                "or read_file) to actually perform and verify the action."
                                            ),
                                        },
                                    ]
                                )
                            )
                            continue
                        break
                    any_tool_called = True
                    if round_idx >= max_tool_rounds:
                        break
                    # Check doom-loop guard before executing repeated identical calls.
                    loop_err: str | None = None
                    for rc in round_calls:
                        fn_obj = rc.get("function") or {}
                        try:
                            rc_args = json.loads(str(fn_obj.get("arguments") or "{}"))
                        except ValueError:
                            rc_args = {}
                        loop_err = loop_guard.check_tool_call(
                            str(fn_obj.get("name") or ""),
                            rc_args if isinstance(rc_args, dict) else {},
                        )
                        if loop_err is not None:
                            break
                    if loop_err is not None:
                        content_parts.append(f"\n\n{loop_err}")
                        self.chat_manager.publish(
                            job, "delta", {"content": f"\n\n{loop_err}"}
                        )
                        await _flush_partial(force=True)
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
                    round_previews: dict[
                        tuple[str, str], tuple[str, bool, dict[str, Any] | None]
                    ] = {}

                    def _cache_key(
                        tool_name: str, args: dict[str, Any]
                    ) -> tuple[str, str]:
                        return tool_name, json.dumps(args, sort_keys=True, default=str)

                    async def _prevalidate_fn(
                        tool_name: str,
                        args: dict[str, Any],
                        _previews: dict[
                            tuple[str, str], tuple[str, bool, dict[str, Any] | None]
                        ] = round_previews,
                    ) -> str | None:
                        err, preview_tuple = await self._prevalidate_tool_call(
                            tool_name,
                            args,
                            notebook_id=notebook_id,
                            workspace_root=effective_ws_root,
                        )
                        if err is None and preview_tuple is not None:
                            _previews[_cache_key(tool_name, args)] = preview_tuple
                        return err

                    async def _approval_fn(
                        tool_name: str,
                        args: dict[str, Any],
                        _previews: dict[
                            tuple[str, str], tuple[str, bool, dict[str, Any] | None]
                        ] = round_previews,
                        _touched: dict[str, dict[str, Any]] = touched_files,
                    ) -> tuple[bool, str]:
                        if tool_name == "run_command":
                            return await self._evaluate_command_gate(
                                job=job,
                                node=node,
                                assistant_msg=assistant_msg,
                                args=args,
                                notebook_id=notebook_id,
                                workspace_id=workspace_id,
                                workspace_root=effective_ws_root,
                                http_client=client,
                                flush_partial=_flush_partial,
                            )
                        if (
                            tool_name in {"write_file", "patch_file"}
                            and workspace_id is not None
                            and effective_ws_root
                        ):
                            self._snapshot_workspace_file_before_edit(
                                workspace_root=effective_ws_root,
                                rel_path=str(args.get("path") or ""),
                                touched_files=_touched,
                            )
                            return True, ""
                        cached = _previews.pop(_cache_key(tool_name, args), None)
                        cached_preview = (
                            (cached[0], cached[1]) if cached is not None else None
                        )
                        cached_meta = cached[2] if cached is not None else None
                        return await self._request_tool_approval(
                            job=job,
                            node=node,
                            assistant_msg=assistant_msg,
                            tool_name=tool_name,
                            args=args,
                            notebook_id=notebook_id,
                            workspace_id=workspace_id,
                            workspace_root=effective_ws_root,
                            flush_partial=_flush_partial,
                            prepared_preview=cached_preview,
                            prepared_diff_meta=cached_meta,
                        )

                    async def _on_tool_start(tool_name: str) -> None:
                        nonlocal turn_checkpoint_created
                        if (
                            not turn_checkpoint_created
                            and tool_name in _MUTATING_WORKSPACE_TOOLS
                            and workspace_id is not None
                            and effective_ws_root
                        ):
                            turn_checkpoint_created = True
                            try:
                                cp = await asyncio.to_thread(
                                    create_checkpoint,
                                    Path(effective_ws_root),
                                    label=f"chat-{assistant_msg.conversation_id}-msg-{assistant_msg.id}",
                                )
                                cp_seg = {
                                    "type": "checkpoint",
                                    "ref": cp.ref,
                                    "workspace_id": workspace_id,
                                    "label": cp.label,
                                }
                                job.segments.append(cp_seg)
                                self.chat_manager.publish(job, "checkpoint", cp_seg)
                                await _flush_partial(force=True)
                            except Exception:
                                logger.warning(
                                    "Pre-edit checkpoint creation failed for workspace %s",
                                    workspace_id,
                                    exc_info=True,
                                )
                        self.chat_manager.publish(
                            job,
                            "status",
                            {
                                "text": f"Running tool: {tool_name}\u2026",
                                "node_name": node.node_name,
                                "state": "tool",
                            },
                        )

                    tool_messages, traces = await execute_tool_calls(
                        round_calls,
                        tool_registry,
                        http_client=client,
                        settings=self.settings,
                        builtin_handlers=builtin_handlers,
                        approval_fn=(
                            _approval_fn
                            if self.settings.agent_require_tool_approval
                            else None
                        ),
                        prevalidate_fn=(
                            _prevalidate_fn
                            if self.settings.agent_require_tool_approval
                            else None
                        ),
                        on_tool_start=_on_tool_start,
                    )
                    self.chat_manager.publish(job, "tool_result", {"results": traces})
                    if notebook_id is not None:
                        updated_source_ids: list[int] = []
                        for tr, call in zip(traces, round_calls, strict=False):
                            if tr.get("status") != "ok":
                                continue
                            tname = tr.get("name")
                            if tname == "patch_notebook_source":
                                raw_args = call.get("function", {}).get(
                                    "arguments", "{}"
                                )
                                try:
                                    parsed_args = (
                                        json.loads(raw_args)
                                        if isinstance(raw_args, str)
                                        else raw_args
                                    )
                                except ValueError:
                                    parsed_args = {}
                                if isinstance(parsed_args, dict):
                                    sid = parse_optional_int(
                                        parsed_args.get("source_id")
                                    )
                                    if (
                                        sid is not None
                                        and sid not in updated_source_ids
                                    ):
                                        updated_source_ids.append(sid)
                            elif tname == "save_notebook_source":
                                out_txt = str(tr.get("output", ""))
                                marker_idx = out_txt.find("(id=")
                                if marker_idx != -1:
                                    end_idx = out_txt.find(")", marker_idx + 4)
                                    if end_idx != -1:
                                        sid = parse_optional_int(
                                            out_txt[marker_idx + 4 : end_idx]
                                        )
                                        if (
                                            sid is not None
                                            and sid not in updated_source_ids
                                        ):
                                            updated_source_ids.append(sid)
                        if updated_source_ids:
                            self.chat_manager.publish(
                                job,
                                "notebook_source_updated",
                                {
                                    "notebook_id": notebook_id,
                                    "source_ids": updated_source_ids,
                                },
                            )
                    for tr in traces:
                        reasoning_parts.append(
                            f"\n[tool_call {tr['name']} ({tr['status']})]: {tr['output']}\n"
                        )
                    if (
                        fast_write_finish
                        and traces
                        and all(
                            tr.get("status") == "ok"
                            and tr.get("name") in _TERMINAL_WRITE_TOOLS
                            for tr in traces
                        )
                    ):
                        confirm_body = (
                            str(traces[0]["output"])
                            if len(traces) == 1
                            else "\n".join(f"- {tr['output']}" for tr in traces)
                        )
                        confirm_chunk = (
                            f"\n\n{confirm_body}" if content_parts else confirm_body
                        )
                        content_parts.append(confirm_chunk)
                        self.chat_manager.publish(
                            job, "delta", {"content": confirm_chunk}
                        )
                        await _flush_partial(force=True)
                        break
                    next_tool_calls = (
                        round_calls
                        if self.settings.agent_preserve_kv_prefix
                        else _compact_completed_tool_calls(round_calls, traces)
                    )
                    upstream_payload["messages"] = [
                        *upstream_payload["messages"],
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": next_tool_calls,
                        },
                        *tool_messages,
                    ]
            finally:
                if owns_client:
                    await client.aclose()
                    await web_client.aclose()

            assembled_text, summary = acc.finalize()
            final_content = "".join(content_parts) or assembled_text
            final_reasoning = "".join(reasoning_parts)
            metrics_text = _format_turn_metrics(round_perfs)
            await self.db.complete_request(
                req_record.id,
                status="completed",
                assembled_text=(
                    final_content if self.settings.request_log_store_content else None
                ),
                response_json=summary
                if self.settings.request_log_store_content
                else None,
            )
            if workspace_id is not None and touched_files and effective_ws_root:
                self._finalize_workspace_copilot_review(
                    job=job,
                    workspace_id=workspace_id,
                    workspace_root=effective_ws_root,
                    assistant_msg_id=assistant_msg.id,
                    touched_files=touched_files,
                    segments=job.segments,
                )
            await self.db.update_chat_message(
                assistant_msg.id,
                content=final_content,
                reasoning=final_reasoning,
                status="completed",
                node_name=node.node_name,
                segments=list(job.segments),
                metrics_text=metrics_text,
            )
            done_payload: dict[str, Any] = {"node_name": node.node_name}
            if metrics_text:
                done_payload["metrics_text"] = metrics_text
            self.chat_manager.publish(job, "done", done_payload)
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
            if workspace_id is not None and touched_files and effective_ws_root:
                self._finalize_workspace_copilot_review(
                    job=job,
                    workspace_id=workspace_id,
                    workspace_root=effective_ws_root,
                    assistant_msg_id=assistant_msg.id,
                    touched_files=touched_files,
                    segments=job.segments,
                )
            await self.db.update_chat_message(
                assistant_msg.id,
                content=partial_content,
                reasoning=partial_reasoning,
                status="stopped",
                node_name=node_name_used,
                segments=list(job.segments),
            )
            self.chat_manager.publish(job, "status", {"text": "Stopped"})
            self.chat_manager.publish(job, "done", {"stopped": True})
        except (
            httpx.HTTPError,
            LLMProxyError,
            ValueError,
            RuntimeError,
            OSError,
        ) as exc:
            if isinstance(exc, httpx.HTTPError) and node_name_used:
                sc = getattr(self.app_state, "status_cache", None)
                if sc is not None and hasattr(sc, "invalidate"):
                    sc.invalidate(node_name_used)
            logger.warning(
                "Chat turn failed (conv=%s, msg=%s): %s", conv_id, assistant_msg.id, exc
            )
            clean_err = sanitize_error_text(str(exc))
            client_err = public_error_message(
                exc, fallback="Chat request failed; check server logs."
            )
            if req_record is not None:
                await self.db.complete_request(
                    req_record.id, status="failed", error=clean_err
                )
            if workspace_id is not None and touched_files and effective_ws_root:
                self._finalize_workspace_copilot_review(
                    job=job,
                    workspace_id=workspace_id,
                    workspace_root=effective_ws_root,
                    assistant_msg_id=assistant_msg.id,
                    touched_files=touched_files,
                    segments=job.segments,
                )
            await self.db.update_chat_message(
                assistant_msg.id,
                content="".join(content_parts) or f"Error: {client_err}",
                reasoning="".join(reasoning_parts),
                status="failed",
                node_name=node_name_used,
                segments=list(job.segments),
            )
            self.chat_manager.publish(job, "error", {"message": client_err})
        finally:
            await stack.aclose()

    async def _resolve_compaction_target(
        self,
        *,
        fallback_target: UpstreamTarget,
        fallback_headers: dict[str, str],
    ) -> tuple[str, dict[str, str], str]:
        """Resolve an optional lightweight local model for context compaction.

        Only offloads when ``agent_compaction_model`` is configured and its hosting node
        is already online or always-on (never waking a sleeping GPU node for compaction).
        """
        compaction_model = self.settings.agent_compaction_model.strip()
        if not compaction_model:
            return (
                fallback_target.target_url,
                fallback_headers,
                fallback_target.upstream_model,
            )
        try:
            selector = NodeSelector(self.db)
            comp_node, comp_instance = await selector.select_target(
                model=compaction_model
            )
            if (
                comp_node.state != "online"
                and getattr(comp_node, "power_type", "") != "always_on"
            ):
                return (
                    fallback_target.target_url,
                    fallback_headers,
                    fallback_target.upstream_model,
                )
            comp_target = await resolve_upstream_target(
                self.db,
                comp_node,
                comp_instance,
                "/v1/chat/completions",
                model=compaction_model,
            )
            comp_headers: dict[str, str] = {"Content-Type": "application/json"}
            if comp_target.auth_header:
                comp_headers["Authorization"] = comp_target.auth_header
            return comp_target.target_url, comp_headers, comp_target.upstream_model
        except (LLMProxyError, ValueError, RuntimeError):
            return (
                fallback_target.target_url,
                fallback_headers,
                fallback_target.upstream_model,
            )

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
        notebook_id: int | None = None,
        active_source_id: int | None = None,
        max_context_length: int | None = None,
        reserved_tokens: int = 0,
    ) -> tuple[list[dict[str, Any]], bool]:
        context_length = (
            instance.model_context_lengths.get(chosen_model, 8192)
            if instance is not None and chosen_model
            else 8192
        )
        if max_context_length is not None and max_context_length > 0:
            context_length = min(context_length, max_context_length)
        all_msgs = await self.db.list_chat_messages(conv_id)
        history = [
            m
            for m in all_msgs
            if m.id != assistant_id
            and not (
                m.role == "assistant"
                and (m.status != "completed" or not m.content.strip())
            )
        ]

        prompt_block = ""
        sources_meta: list[dict[str, Any]] = []
        full_sources_loaded = False
        if notebook_id is not None:
            user_msgs = [m.content for m in history if m.role == "user"]
            latest_query = user_msgs[-1] if user_msgs else ""
            if len(latest_query) < 40 and len(user_msgs) >= 2:
                latest_query = f"{user_msgs[-2]} {latest_query}".strip()
            prompt_block, sources_meta = await select_notebook_prompt_context(
                db=self.db,
                notebook_id=notebook_id,
                query=latest_query,
                context_length=max(512, context_length - max(0, reserved_tokens)),
                settings=self.settings,
                http_client=client,
            )
            full_sources_loaded = bool(sources_meta) and all(
                bool(item.get("full_context")) for item in sources_meta
            )

        total_reserved = max(0, reserved_tokens) + (
            estimate_tokens(prompt_block) if prompt_block else 0
        )
        active_summary = conv_summary
        dropped, kept = select_context_window(
            history,
            system_prompt=system_prompt,
            summary=active_summary,
            context_length=context_length,
            reserved_tokens=total_reserved,
        )
        unsummarized = [m for m in dropped if m.id > conv_summary_through]
        if unsummarized:
            self.chat_manager.publish(
                job,
                "status",
                {"text": f"Compacting context ({len(unsummarized)} turns)…"},
            )
            comp_url, comp_headers, comp_model = await self._resolve_compaction_target(
                fallback_target=target,
                fallback_headers=headers,
            )
            new_summary = await _summarize_dropped_turns(
                client=client,
                target_url=comp_url,
                headers=comp_headers,
                model=comp_model,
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
                    reserved_tokens=total_reserved,
                )

        api_messages: list[dict[str, Any]] = []
        if system_prompt.strip():
            api_messages.append({"role": "system", "content": system_prompt.strip()})
        if active_summary.strip():
            api_messages.append(
                {
                    "role": "system",
                    "content": f"Earlier conversation summary:\n{active_summary.strip()}",
                }
            )
        if prompt_block:
            self.chat_manager.publish(job, "sources", {"sources": sources_meta})
            api_messages.append({"role": "system", "content": prompt_block})
        if notebook_id is not None and active_source_id is not None:
            active_src = await self.db.get_notebook_source(
                notebook_id, active_source_id
            )
            if active_src is not None:
                api_messages.append(
                    {
                        "role": "system",
                        "content": (
                            f"Currently focused Notebook source tab: '{active_src.title}' "
                            f"(source_id={active_src.id}). Prefer this source when the user "
                            "refers to 'this file' or 'the open source'."
                        ),
                    }
                )
        supports_vision = model_supports_vision(instance, chosen_model)
        for msg in kept:
            if msg.role == "user" and msg.segments:
                api_messages.append(
                    {
                        "role": "user",
                        "content": build_user_openai_content(
                            msg.content,
                            msg.segments,
                            supports_vision=supports_vision,
                        ),
                    }
                )
            else:
                api_messages.append({"role": msg.role, "content": msg.content})
        return _normalize_messages_for_chat_template(api_messages), full_sources_loaded

    async def _prevalidate_tool_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        notebook_id: int | None,
        workspace_root: str | None = None,
    ) -> tuple[str | None, tuple[str, bool, dict[str, Any] | None] | None]:
        """Validate mutable patch targets and return (error, cached_preview_tuple) in one pass."""
        edits_arg = args.get("edits") if isinstance(args.get("edits"), list) else None
        replace_all_arg = parse_optional_bool(args.get("replace_all"))
        if tool_name == "patch_notebook_source" and notebook_id is not None:
            parsed_source_id = parse_optional_int(args.get("source_id")) or 0
            err, preview, diff_meta = await prepare_notebook_source_patch_with_meta(
                self.db,
                notebook_id,
                parsed_source_id,
                old_text=str(args.get("old_text", "") or ""),
                new_text=str(args.get("new_text", "") or ""),
                new_title=(
                    str(args["new_title"])
                    if args.get("new_title") is not None
                    else None
                ),
                start_line=parse_optional_int(args.get("start_line")),
                end_line=parse_optional_int(args.get("end_line")),
                edits=edits_arg,
                replace_all=replace_all_arg,
            )
            return err, (preview, True, diff_meta)
        if tool_name == "patch_file":
            err, preview = prepare_file_patch(
                workspace_root or self.settings.agent_workspace_root,
                str(args.get("path", "")),
                old_text=str(args.get("old_text", "") or ""),
                new_text=str(args.get("new_text", "") or ""),
                start_line=parse_optional_int(args.get("start_line")),
                end_line=parse_optional_int(args.get("end_line")),
                edits=edits_arg,
                replace_all=replace_all_arg,
            )
            return err, (preview, True, None)
        return None, None

    async def _build_approval_preview(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        notebook_id: int | None,
        workspace_root: str | None = None,
    ) -> tuple[str, bool]:
        """Build the unified diff or command preview string and `is_diff` flag for approval cards."""
        is_diff = tool_name in {"patch_file", "write_file", "patch_notebook_source"}
        edits_arg = args.get("edits") if isinstance(args.get("edits"), list) else None
        replace_all_arg = parse_optional_bool(args.get("replace_all"))
        if tool_name == "run_command":
            return str(args.get("command", "")), is_diff
        if tool_name == "patch_notebook_source" and notebook_id is not None:
            parsed_source_id = parse_optional_int(args.get("source_id")) or 0
            preview = await preview_notebook_source_patch(
                self.db,
                notebook_id,
                parsed_source_id,
                old_text=str(args.get("old_text", "") or ""),
                new_text=str(args.get("new_text", "") or ""),
                new_title=(
                    str(args["new_title"])
                    if args.get("new_title") is not None
                    else None
                ),
                start_line=parse_optional_int(args.get("start_line")),
                end_line=parse_optional_int(args.get("end_line")),
                edits=edits_arg,
                replace_all=replace_all_arg,
            )
            return preview, is_diff
        if tool_name == "patch_file":
            preview = preview_file_patch(
                workspace_root or self.settings.agent_workspace_root,
                str(args.get("path", "")),
                old_text=str(args.get("old_text", "") or ""),
                new_text=str(args.get("new_text", "") or ""),
                start_line=parse_optional_int(args.get("start_line")),
                end_line=parse_optional_int(args.get("end_line")),
                edits=edits_arg,
                replace_all=replace_all_arg,
            )
            return preview, is_diff
        if tool_name == "write_file":
            preview = preview_file_write(
                workspace_root or self.settings.agent_workspace_root,
                str(args.get("path", "")),
                content=str(args.get("content", "")),
            )
            return preview, is_diff
        if tool_name == "delete_file":
            return f"Delete file: {args.get('path', '')}", False
        if tool_name == "move_file":
            return f"Move {args.get('src_path', '')} -> {args.get('dst_path', '')}", False
        return (
            f"{args.get('path', '')} ({len(str(args.get('content', '')))} chars)",
            is_diff,
        )

    @staticmethod
    def _snapshot_workspace_file_before_edit(
        *,
        workspace_root: str,
        rel_path: str,
        touched_files: dict[str, dict[str, Any]],
    ) -> None:
        """Capture pre-turn file contents once before the first write/patch in a turn."""
        cleaned = rel_path.strip().lstrip("/")
        if not cleaned or cleaned in touched_files:
            return
        base = Path(workspace_root).resolve()
        candidate = (base / cleaned).resolve()
        try:
            rel = candidate.relative_to(base).as_posix()
        except ValueError:
            return
        if rel in touched_files:
            return
        existed = candidate.is_file()
        original = (
            candidate.read_text(encoding="utf-8", errors="replace") if existed else ""
        )
        touched_files[rel] = {
            "path": rel,
            "existed": existed,
            "original_content": original,
        }

    def _finalize_workspace_copilot_review(
        self,
        *,
        job: ChatStreamJob,
        workspace_id: int,
        workspace_root: str,
        assistant_msg_id: int,
        touched_files: dict[str, dict[str, Any]],
        segments: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Compare final on-disk workspace files against pre-turn snapshots and emit one review."""
        import difflib
        from uuid import uuid4

        base = Path(workspace_root).resolve()
        review_files: list[dict[str, Any]] = []
        for rel, snap in touched_files.items():
            candidate = (base / rel).resolve()
            try:
                candidate.relative_to(base)
            except ValueError:
                continue
            proposed = (
                candidate.read_text(encoding="utf-8", errors="replace")
                if candidate.is_file()
                else ""
            )
            original = str(snap.get("original_content") or "")
            existed = bool(snap.get("existed"))
            if existed and proposed == original:
                continue
            diff_lines = list(
                difflib.unified_diff(
                    original.splitlines(),
                    proposed.splitlines(),
                    lineterm="",
                )
            )
            additions = sum(
                1
                for ln in diff_lines
                if ln.startswith("+") and not ln.startswith("+++")
            )
            deletions = sum(
                1
                for ln in diff_lines
                if ln.startswith("-") and not ln.startswith("---")
            )
            if not existed and additions == 0 and proposed:
                additions = len(proposed.splitlines())
            review_files.append(
                {
                    "path": rel,
                    "existed": existed,
                    "original_content": original,
                    "proposed_content": proposed,
                    "additions": additions,
                    "deletions": deletions,
                    "status": "pending",
                }
            )
        if not review_files:
            return None
        review_seg: dict[str, Any] = {
            "type": "copilot_review",
            "review_id": uuid4().hex[:16],
            "workspace_id": workspace_id,
            "message_id": assistant_msg_id,
            "status": "pending",
            "files": review_files,
        }
        segments.append(review_seg)
        self.chat_manager.publish(job, "copilot_review", review_seg)
        return review_seg

    async def _evaluate_command_gate(
        self,
        *,
        job: ChatStreamJob,
        node: NodeRecord,
        assistant_msg: ChatMessage,
        args: dict[str, Any],
        notebook_id: int | None,
        workspace_id: int | None,
        workspace_root: str | None,
        http_client: httpx.AsyncClient,
        flush_partial: Callable[..., Awaitable[None]],
    ) -> tuple[bool, str]:
        """Gate ``run_command`` via static destructive check, project whitelist, and Bosgame guard."""
        from llm_proxy.ui.command_guard import evaluate_command_safety
        from llm_proxy.ui.policy_engine import (
            classify_command_risk,
            is_command_whitelisted,
        )

        cmd = str(args.get("command") or "")
        if classify_command_risk(cmd) == "destructive":
            return await self._request_tool_approval(
                job=job,
                node=node,
                assistant_msg=assistant_msg,
                tool_name="run_command",
                args=args,
                notebook_id=notebook_id,
                workspace_id=workspace_id,
                workspace_root=workspace_root,
                flush_partial=flush_partial,
                guard_reason="Blocked by static destructive-command policy.",
            )

        session_rules = self.chat_manager.get_always_allow_commands(
            assistant_msg.conversation_id
        )
        if session_rules and is_command_whitelisted(cmd, session_rules):
            return True, ""

        if workspace_id is not None and hasattr(self.db, "get_workspace"):
            ws_rec = await self.db.get_workspace(workspace_id)  # type: ignore[attr-defined]
            if ws_rec is not None and is_command_whitelisted(
                cmd, ws_rec.command_whitelist
            ):
                return True, ""

        guard_reason = ""
        if self.settings.agent_command_guard_enabled:
            guard_node = (
                self.settings.agent_command_guard_node or "bosgame"
            ).strip()
            self.chat_manager.publish(
                job,
                "status",
                {
                    "text": f"Checking command safety on {guard_node}…",
                    "node_name": node.node_name,
                    "state": "tool",
                },
            )
            verdict = await evaluate_command_safety(
                command=cmd,
                workspace_root=workspace_root,
                db=self.db,
                power_manager=self.power_manager,
                settings=self.settings,
                http_client=http_client,
            )
            if not verdict.dangerous:
                return True, ""
            guard_reason = verdict.reason

        return await self._request_tool_approval(
            job=job,
            node=node,
            assistant_msg=assistant_msg,
            tool_name="run_command",
            args=args,
            notebook_id=notebook_id,
            workspace_id=workspace_id,
            workspace_root=workspace_root,
            flush_partial=flush_partial,
            guard_reason=guard_reason,
        )

    async def _request_tool_approval(
        self,
        *,
        job: ChatStreamJob,
        node: NodeRecord,
        assistant_msg: ChatMessage,
        tool_name: str,
        args: dict[str, Any],
        notebook_id: int | None,
        workspace_id: int | None = None,
        workspace_root: str | None = None,
        flush_partial: Callable[..., Awaitable[None]],
        prepared_preview: tuple[str, bool] | None = None,
        prepared_diff_meta: dict[str, Any] | None = None,
        guard_reason: str = "",
    ) -> tuple[bool, str]:
        """Emit an approval card, persist its state in segments, and wait for user decision/feedback."""
        entry = self.chat_manager.create_approval(
            assistant_msg.id,
            tool_name,
            args,
            workspace_id=workspace_id,
            conversation_id=assistant_msg.conversation_id,
        )
        if prepared_preview is not None:
            preview, is_diff = prepared_preview
        else:
            preview, is_diff = await self._build_approval_preview(
                tool_name,
                args,
                notebook_id=notebook_id,
                workspace_root=workspace_root,
            )
        if tool_name == "run_command" and guard_reason:
            preview = f"[Bosgame Gate: {guard_reason}]\n{preview}"
        approval_seg: dict[str, str] = {
            "type": "approval",
            "approval_id": entry.approval_id,
            "name": tool_name,
            "preview": preview,
            "is_diff": "1" if is_diff else "",
            "status": "pending",
            "feedback": "",
        }
        sse_payload: dict[str, Any] = {
            "approval_id": entry.approval_id,
            "name": tool_name,
            "preview": preview,
            "is_diff": is_diff,
        }
        if tool_name == "run_command":
            cmd_str = str(args.get("command") or "")
            approval_seg["command"] = cmd_str
            sse_payload["command"] = cmd_str
        if tool_name == "patch_notebook_source" and notebook_id is not None:
            diff_meta = prepared_diff_meta
            if diff_meta is None and prepared_preview is None:
                raw_sid = parse_optional_int(args.get("source_id")) or 0
                if raw_sid > 0:
                    diff_meta = await prepare_notebook_source_diff_meta(
                        self.db,
                        notebook_id,
                        raw_sid,
                        old_text=str(args.get("old_text", "") or ""),
                        new_text=str(args.get("new_text", "") or ""),
                        new_title=str(args.get("new_title", "") or "") or None,
                        start_line=parse_optional_int(args.get("start_line")),
                        end_line=parse_optional_int(args.get("end_line")),
                        edits=args.get("edits")
                        if isinstance(args.get("edits"), list)
                        else None,
                        replace_all=parse_optional_bool(args.get("replace_all")),
                    )
            if diff_meta is not None:
                sse_payload.update(diff_meta)
                approval_seg["source_id"] = str(diff_meta["source_id"])
                approval_seg["source_title"] = str(diff_meta["source_title"])
                approval_seg["additions"] = str(diff_meta["additions"])
                approval_seg["deletions"] = str(diff_meta["deletions"])
        job.segments.append(approval_seg)
        self.chat_manager.publish(
            job,
            "tool_approval",
            sse_payload,
        )
        self.chat_manager.publish(
            job,
            "status",
            {
                "text": f"Awaiting approval: {tool_name}",
                "node_name": node.node_name,
                "state": "waking",
            },
        )
        try:
            await asyncio.wait_for(
                entry.event.wait(),
                timeout=float(self.settings.agent_approval_idle_timeout_seconds),
            )
            approval_seg["feedback"] = entry.feedback
            if entry.approved:
                approval_seg["status"] = "approved"
            elif entry.feedback:
                approval_seg["status"] = "feedback"
            else:
                approval_seg["status"] = "denied"
            await flush_partial(force=True)
            return entry.approved, entry.feedback
        except TimeoutError:
            approval_seg["status"] = "denied"
            await flush_partial(force=True)
            return False, ""
        finally:
            self.chat_manager.pop_approval(entry.approval_id)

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
        allow_tool_json_retry: bool = False,
        allow_context_retry: bool = False,
        context_limit_out: list[int] | None = None,
        perf_out: list[dict[str, Any]] | None = None,
    ) -> Literal["ok", "retry_tool_json", "retry_context", "error"]:
        self.chat_manager.publish(
            job,
            "status",
            {
                "text": f"Streaming ({node.node_name})…",
                "node_name": node.node_name,
                "state": "streaming",
            },
        )
        round_start = time.monotonic()
        first_token_at: float | None = None
        round_timings: dict[str, Any] | None = None
        round_usage: dict[str, Any] | None = None
        think_splitter = ThinkTagSplitter()
        content_rep = StreamRepetitionDetector()
        reason_rep = StreamRepetitionDetector()
        repetition_triggered = False

        async def _process_sse_line(line: str) -> bool:
            nonlocal first_token_at, round_timings, round_usage
            evt = parse_sse_data_line(line)
            if evt is None:
                return False
            acc.feed_event(evt)
            if isinstance(evt.get("timings"), dict):
                round_timings = evt["timings"]
            if isinstance(evt.get("usage"), dict):
                round_usage = evt["usage"]
            choices = evt.get("choices")
            if not isinstance(choices, list) or not choices:
                return False
            delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
            if not isinstance(delta, dict):
                return False
            text_piece = delta.get("content")
            reason_piece = delta.get("reasoning_content")
            out_delta: dict[str, str] = {}
            loop_hit = False
            if isinstance(text_piece, str) and text_piece:
                if first_token_at is None:
                    first_token_at = time.monotonic()
                clean_text, inline_reason = think_splitter.feed(text_piece)
                if clean_text:
                    content_parts.append(clean_text)
                    out_delta["content"] = clean_text
                    if content_rep.feed(clean_text):
                        loop_hit = True
                if inline_reason:
                    reasoning_parts.append(inline_reason)
                    out_delta["reasoning"] = out_delta.get("reasoning", "") + inline_reason
                    if reason_rep.feed(inline_reason):
                        loop_hit = True
            if isinstance(reason_piece, str) and reason_piece:
                if first_token_at is None:
                    first_token_at = time.monotonic()
                reasoning_parts.append(reason_piece)
                out_delta["reasoning"] = out_delta.get("reasoning", "") + reason_piece
                if reason_rep.feed(reason_piece):
                    loop_hit = True
            if tool_acc is not None and "tool_calls" in delta:
                if first_token_at is None:
                    first_token_at = time.monotonic()
                tool_acc.feed_delta(delta.get("tool_calls"))
            if out_delta:
                self.chat_manager.publish(job, "delta", out_delta)
                await flush_partial()
            return loop_hit

        async with client.stream(
            "POST",
            target.target_url,
            headers=headers,
            json=upstream_payload,
        ) as upstream_resp:
            if upstream_resp.status_code >= 400:
                err_body = (await upstream_resp.aread()).decode("utf-8", "replace")
                if upstream_resp.status_code == 400 and allow_context_retry:
                    parsed_n_ctx = _parse_exceeded_context_size(err_body)
                    if parsed_n_ctx is not None:
                        if context_limit_out is not None:
                            context_limit_out.append(parsed_n_ctx)
                        return "retry_context"
                if (
                    upstream_resp.status_code == 500
                    and allow_tool_json_retry
                    and "failed to parse tool call arguments as json"
                    in err_body.lower()
                ):
                    return "retry_tool_json"
                msg = sanitize_error_text(
                    f"Upstream HTTP {upstream_resp.status_code}: {err_body[:300]}"
                )
                await self.db.complete_request(
                    req_record.id, status="failed", error=msg
                )
                await self.db.update_chat_message(
                    assistant_msg.id,
                    content=msg,
                    status="failed",
                    node_name=node.node_name,
                )
                self.chat_manager.publish(job, "error", {"message": msg})
                return "error"

            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            line_buf = ""
            async for chunk in upstream_resp.aiter_bytes():
                line_buf += decoder.decode(chunk, final=False)
                while "\n" in line_buf:
                    line, line_buf = line_buf.split("\n", 1)
                    if await _process_sse_line(line):
                        repetition_triggered = True
                        break
                if repetition_triggered:
                    break
            if not repetition_triggered:
                line_buf += decoder.decode(b"", final=True)
                if line_buf.strip() and await _process_sse_line(line_buf):
                    repetition_triggered = True
            if repetition_triggered:
                notice = "\n\n[Stopped: repetition loop detected]"
                content_parts.append(notice)
                self.chat_manager.publish(job, "delta", {"content": notice})
                await flush_partial(force=True)
            else:
                tail_content, tail_reason = think_splitter.flush()
                if tail_content or tail_reason:
                    tail_delta: dict[str, str] = {}
                    if tail_content:
                        content_parts.append(tail_content)
                        tail_delta["content"] = tail_content
                    if tail_reason:
                        reasoning_parts.append(tail_reason)
                        tail_delta["reasoning"] = tail_reason
                    self.chat_manager.publish(job, "delta", tail_delta)
                    await flush_partial()
            if perf_out is not None:
                round_end = time.monotonic()
                ttft_ms = (
                    ((first_token_at - round_start) * 1000.0) if first_token_at else 0.0
                )
                decode_ms = (
                    ((round_end - first_token_at) * 1000.0) if first_token_at else 0.0
                )
                perf_out.append(
                    {
                        "timings": round_timings,
                        "usage": round_usage,
                        "ttft_ms": ttft_ms,
                        "decode_ms": decode_ms,
                    }
                )
            return "ok"

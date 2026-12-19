"""Chat context windowing, rolling summary compaction, and background SSE stream manager."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

import httpx

from llm_proxy.models import ChatMessage, format_conversation_markdown
from llm_proxy.protocols import DatabaseProtocol


def estimate_tokens(text: str) -> int:
    """Approximate token count (~4 chars/token plus per-message framing overhead)."""
    return max(1, (len(text) + 3) // 4 + 4)


__all__ = [
    "ChatStreamJob",
    "ChatStreamManager",
    "estimate_tokens",
    "format_conversation_markdown",
    "select_context_window",
]


def select_context_window(
    history: list[ChatMessage],
    *,
    system_prompt: str,
    summary: str,
    context_length: int,
    reserved_tokens: int = 0,
) -> tuple[list[ChatMessage], list[ChatMessage]]:
    """Split history into (dropped_older, kept_recent) within ~78% of context_length."""
    if not history:
        return [], []
    budget = max(512, int(context_length * 0.78))
    used = max(0, int(reserved_tokens))
    if system_prompt.strip():
        used += estimate_tokens(system_prompt.strip())
    if summary.strip():
        used += estimate_tokens(f"Earlier conversation summary:\n{summary.strip()}")
    remaining = max(256, budget - used)

    kept_rev: list[ChatMessage] = []
    for idx, msg in enumerate(reversed(history)):
        cost = estimate_tokens(msg.content)
        if idx == 0 or cost <= remaining:
            kept_rev.append(msg)
            remaining -= cost
        else:
            break

    kept = list(reversed(kept_rev))
    cut = len(history) - len(kept)
    return history[:cut], kept


async def _summarize_dropped_turns(
    *,
    client: httpx.AsyncClient,
    target_url: str,
    headers: dict[str, str],
    model: str,
    previous_summary: str,
    dropped_messages: list[ChatMessage],
    context_length: int,
) -> str:
    """Compact dropped turns into a nuance-preserving rolling summary."""
    transcript_lines = [f"{m.role.upper()}: {m.content}" for m in dropped_messages]
    transcript = "\n\n".join(transcript_lines)
    max_input_chars = max(2000, int(context_length * 2.2))
    if len(transcript) > max_input_chars:
        transcript = transcript[-max_input_chars:]

    parts: list[str] = []
    if previous_summary.strip():
        parts.append(f"Previous summary:\n{previous_summary.strip()}")
    parts.append(f"New conversation turns to merge into the summary:\n{transcript}")

    req_payload: dict[str, Any] = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "Maintain a dense, accurate rolling summary of this conversation. "
                    "Preserve technical nuances, exact file paths, symbol names, constraints, "
                    "numbers, user preferences, decisions made, and open questions. Omit filler."
                ),
            },
            {"role": "user", "content": "\n\n".join(parts)},
        ],
        "stream": False,
        "temperature": 0.2,
        "max_tokens": min(1024, max(256, context_length // 6)),
    }
    if model:
        req_payload["model"] = model

    try:
        resp = await client.post(
            target_url, headers=headers, json=req_payload, timeout=30.0
        )
        if resp.status_code >= 400:
            return previous_summary
        data = resp.json()
        choices = data.get("choices") if isinstance(data, dict) else None
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message") if isinstance(choices[0], dict) else None
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, str) and content.strip():
                return content.strip()
    except (httpx.HTTPError, ValueError, TypeError):
        pass
    return previous_summary


@dataclass
class ChatStreamJob:
    """In-flight background chat generation job decoupled from HTTP client lifetimes."""

    message_id: int
    status_text: str = "Starting…"
    content: str = ""
    reasoning: str = ""
    task: asyncio.Task[None] | None = None
    subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]] | None]] = field(
        default_factory=set
    )
    sources: list[dict[str, Any]] | None = None
    pending_approval: dict[str, Any] | None = None
    metrics_text: str = ""
    segments: list[dict[str, Any]] = field(default_factory=list)
    break_thinking: bool = False
    break_content: bool = False
    done: bool = False


def _append_segment(
    job: ChatStreamJob,
    seg_type: Literal["thinking", "content"],
    text: str,
) -> None:
    """Append streamed reasoning or output into chronological segments, breaking on transitions."""
    should_break = job.break_thinking if seg_type == "thinking" else job.break_content
    if job.segments and job.segments[-1]["type"] == seg_type and not should_break:
        job.segments[-1]["text"] += text
    else:
        job.segments.append({"type": seg_type, "text": text})
    if seg_type == "thinking":
        job.break_thinking = False
    else:
        job.break_content = False


@dataclass
class PendingToolApproval:
    """Pending user approval request for a mutating or terminal tool call."""

    approval_id: str
    message_id: int
    tool_name: str
    arguments: dict[str, Any]
    workspace_id: int | None = None
    conversation_id: int | None = None
    event: asyncio.Event = field(default_factory=asyncio.Event)
    approved: bool = False
    feedback: str = ""


class ChatStreamManager:
    """Manages persistent background chat turns and SSE fan-out subscribers."""

    def __init__(self) -> None:
        self._jobs: dict[int, ChatStreamJob] = {}
        self._approvals: dict[str, PendingToolApproval] = {}
        self._always_allow_commands: dict[int, list[str]] = {}

    def get_approval_conversation_id(self, approval_id: str) -> int | None:
        """Return the conversation ID associated with a pending tool approval, if any."""
        entry = self._approvals.get(approval_id)
        return entry.conversation_id if entry is not None else None

    def add_always_allow_command(self, conversation_id: int, pattern: str) -> None:
        """Record a session-level always-allow command pattern for a conversation."""
        rules = self._always_allow_commands.setdefault(conversation_id, [])
        if pattern not in rules:
            rules.append(pattern)
            if len(rules) > 100:
                del rules[: len(rules) - 100]

    def get_always_allow_commands(self, conversation_id: int) -> list[str]:
        """Return session-level always-allow command patterns for a conversation."""
        return list(self._always_allow_commands.get(conversation_id, []))

    def create_approval(
        self,
        message_id: int,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        workspace_id: int | None = None,
        conversation_id: int | None = None,
    ) -> PendingToolApproval:
        """Register a pending approval request for an in-flight tool call."""
        aid = uuid4().hex[:16]
        entry = PendingToolApproval(
            approval_id=aid,
            message_id=message_id,
            tool_name=tool_name,
            arguments=arguments,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
        )
        self._approvals[aid] = entry
        return entry

    def get_approval(self, approval_id: str) -> PendingToolApproval | None:
        """Return an active pending tool approval entry by ID, if present."""
        return self._approvals.get(approval_id)

    def resolve_approval(
        self,
        approval_id: str,
        *,
        approved: bool,
        feedback: str = "",
    ) -> bool:
        """Resolve a pending tool approval with optional user feedback and wake the turn runner."""
        entry = self._approvals.get(approval_id)
        if entry is None:
            return False
        job = self._jobs.get(entry.message_id)
        if job is not None:
            job.pending_approval = None
        entry.approved = approved
        entry.feedback = feedback
        entry.event.set()
        return True

    def pop_approval(self, approval_id: str) -> None:
        """Remove a completed or timed-out approval entry."""
        self._approvals.pop(approval_id, None)

    def cancel_approvals_for_message(self, message_id: int) -> None:
        """Deny and wake any pending tool approvals tied to a stopped message."""
        for entry in list(self._approvals.values()):
            if entry.message_id == message_id and not entry.event.is_set():
                entry.approved = False
                entry.event.set()

    def get_job(self, message_id: int) -> ChatStreamJob | None:
        """Return the active or completed stream job for a message ID."""
        return self._jobs.get(message_id)

    def publish(self, job: ChatStreamJob, event: str, data: dict[str, Any]) -> None:
        """Update job state and broadcast an SSE event to all subscribers."""
        if event == "status" and "text" in data:
            job.status_text = str(data["text"])
        elif event == "sources" and isinstance(data.get("sources"), list):
            job.sources = data["sources"]
        elif event == "tool_call":
            job.break_thinking = True
            job.break_content = True
        elif event == "tool_approval":
            job.pending_approval = dict(data)
            job.break_thinking = True
            job.break_content = True
        elif event == "tool_result":
            job.pending_approval = None
            job.break_thinking = True
            job.break_content = True
        elif event == "delta":
            reason_piece = data.get("reasoning")
            if isinstance(reason_piece, str) and reason_piece:
                job.reasoning += reason_piece
                _append_segment(job, "thinking", reason_piece)
            text_piece = data.get("content")
            if isinstance(text_piece, str) and text_piece:
                job.content += text_piece
                _append_segment(job, "content", text_piece)
        elif event == "done" and isinstance(data.get("metrics_text"), str):
            job.metrics_text = data["metrics_text"]
        for queue in list(job.subscribers):
            queue.put_nowait((event, data))

    def finish(self, job: ChatStreamJob) -> None:
        """Mark a stream job complete and signal EOF to all subscribers."""
        job.done = True
        for queue in list(job.subscribers):
            queue.put_nowait(None)

    def subscribe(
        self,
        message_id: int,
    ) -> tuple[ChatStreamJob, asyncio.Queue[tuple[str, dict[str, Any]] | None]] | None:
        """Attach a new subscriber queue to an in-progress stream job."""
        job = self._jobs.get(message_id)
        if job is None or job.done:
            return None
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        job.subscribers.add(queue)
        return job, queue

    async def stop(self, message_id: int, db: DatabaseProtocol) -> bool:
        """Cancel a running stream job or mark a stale streaming message stopped."""
        self.cancel_approvals_for_message(message_id)
        job = self._jobs.get(message_id)
        if job is not None and job.task is not None and not job.task.done():
            job.task.cancel()
            return True
        msg = await db.get_chat_message(message_id)
        if msg is not None and msg.status == "streaming":
            await db.update_chat_message(message_id, status="stopped")
            return True
        return False

    async def stop_conversation(
        self, conversation_id: int, db: DatabaseProtocol
    ) -> bool:
        """Stop any running stream jobs or orphaned streaming messages in a conversation."""
        stopped_any = False
        msgs = await db.list_chat_messages(conversation_id)
        for msg in msgs:
            if (msg.status == "streaming" or msg.id in self._jobs) and await self.stop(
                msg.id, db
            ):
                stopped_any = True
        return stopped_any

    def start_job(
        self,
        message_id: int,
        runner_fn: Callable[[ChatStreamJob], Awaitable[None]],
    ) -> tuple[ChatStreamJob, asyncio.Queue[tuple[str, dict[str, Any]] | None]]:
        """Register and launch a background streaming task with an initial subscriber queue."""
        job = ChatStreamJob(message_id=message_id)
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        job.subscribers.add(queue)
        self._jobs[message_id] = job

        async def _launch() -> None:
            try:
                await runner_fn(job)
            finally:
                self.finish(job)
                self._jobs.pop(message_id, None)

        job.task = asyncio.create_task(_launch())
        return job, queue

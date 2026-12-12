"""Chat context windowing, rolling summary compaction, and background SSE stream manager."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from llm_proxy.models import ChatMessage
from llm_proxy.protocols import DatabaseProtocol


def estimate_tokens(text: str) -> int:
    """Approximate token count (~4 chars/token plus per-message framing overhead)."""
    return max(1, (len(text) + 3) // 4 + 4)


def select_context_window(
    history: list[ChatMessage],
    *,
    system_prompt: str,
    summary: str,
    context_length: int,
) -> tuple[list[ChatMessage], list[ChatMessage]]:
    """Split history into (dropped_older, kept_recent) within ~78% of context_length."""
    if not history:
        return [], []
    budget = max(512, int(context_length * 0.78))
    used = 0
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
        resp = await client.post(target_url, headers=headers, json=req_payload, timeout=30.0)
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
    done: bool = False


class ChatStreamManager:
    """Manages persistent background chat turns and SSE fan-out subscribers."""

    def __init__(self) -> None:
        self._jobs: dict[int, ChatStreamJob] = {}

    def get_job(self, message_id: int) -> ChatStreamJob | None:
        """Return the active or completed stream job for a message ID."""
        return self._jobs.get(message_id)

    def publish(self, job: ChatStreamJob, event: str, data: dict[str, Any]) -> None:
        """Update job state and broadcast an SSE event to all subscribers."""
        if event == "status" and "text" in data:
            job.status_text = str(data["text"])
        elif event == "delta":
            text_piece = data.get("content")
            if isinstance(text_piece, str) and text_piece:
                job.content += text_piece
            reason_piece = data.get("reasoning")
            if isinstance(reason_piece, str) and reason_piece:
                job.reasoning += reason_piece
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
        job = self._jobs.get(message_id)
        if job is not None and job.task is not None and not job.task.done():
            job.task.cancel()
            return True
        msg = await db.get_chat_message(message_id)
        if msg is not None and msg.status == "streaming":
            await db.update_chat_message(message_id, status="stopped")
            return True
        return False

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

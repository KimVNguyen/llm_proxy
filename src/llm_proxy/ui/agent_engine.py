"""Core coding-agent loop guard, plan state, mode filtering, and workspace lock registry (S3.5–S3.7)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

AgentMode = Literal["plan", "build", "ask"]

_MUTATING_OR_EXEC_TOOLS = frozenset(
    {
        "write_file",
        "patch_file",
        "delete_file",
        "move_file",
        "run_command",
        "manage_background_task",
        "patch_notebook_source",
        "save_notebook_source",
    }
)


def filter_tools_for_mode(
    openai_tools: list[dict[str, Any]], mode: AgentMode
) -> list[dict[str, Any]]:
    """Filter OpenAI tool schemas according to the active agent mode (plan/build/ask)."""
    if mode == "build":
        return list(openai_tools)
    filtered: list[dict[str, Any]] = []
    for tool in openai_tools:
        name = str((tool.get("function") or {}).get("name", ""))
        if name in _MUTATING_OR_EXEC_TOOLS:
            continue
        if mode == "ask" and name == "update_plan":
            continue
        filtered.append(tool)
    return filtered


class AgentLoopGuard:
    """Prevents runaway agent loops by capping rounds, identical tool calls, and error streaks."""

    def __init__(
        self,
        *,
        max_rounds: int = 50,
        max_identical_calls: int = 3,
        max_consecutive_errors: int = 4,
    ) -> None:
        self.max_rounds = max(1, max_rounds)
        self.max_identical_calls = max(2, max_identical_calls)
        self.max_consecutive_errors = max(1, max_consecutive_errors)
        self._call_counts: dict[str, int] = {}
        self._consecutive_errors = 0

    def check_tool_call(self, tool_name: str, args: dict[str, Any]) -> str | None:
        """Return an error reason if the exact same tool call is repeating in a doom loop."""
        sig = f"{tool_name}:{json.dumps(args, sort_keys=True, default=str)}"
        count = self._call_counts.get(sig, 0) + 1
        self._call_counts[sig] = count
        if count >= self.max_identical_calls:
            return (
                f"Loop guard triggered: '{tool_name}' called {count} times with identical "
                "arguments. Change approach or ask the user for guidance."
            )
        return None

    def record_tool_outcome(self, *, ok: bool) -> str | None:
        """Track consecutive tool failures and halt if the streak exceeds threshold."""
        if ok:
            self._consecutive_errors = 0
            return None
        self._consecutive_errors += 1
        if self._consecutive_errors >= self.max_consecutive_errors:
            return (
                f"Loop guard triggered: {self._consecutive_errors} consecutive tool errors. "
                "Pausing to avoid further failed retries."
            )
        return None


class StreamRepetitionDetector:
    """Detects degenerate token, phrase, and multi-paragraph repetition loops in a streaming LLM response."""

    def __init__(
        self,
        *,
        window_chars: int = 4096,
        min_period: int = 12,
        max_period: int = 1200,
        min_repeats: int = 5,
        long_block_min_period: int = 161,
        long_block_min_repeats: int = 3,
        min_total_chars: int = 120,
        check_stride: int = 24,
    ) -> None:
        self._window_chars = max(512, window_chars)
        self._min_period = max(4, min_period)
        self._max_period = max(self._min_period, max_period)
        self._min_repeats = max(3, min_repeats)
        self._long_block_min_period = max(self._min_period, long_block_min_period)
        self._long_block_min_repeats = max(3, long_block_min_repeats)
        self._min_total_chars = max(60, min_total_chars)
        self._check_stride = max(1, check_stride)
        self._chars_since_check = 0
        self._tail = ""

    def feed(self, chunk: str) -> bool:
        """Append a streamed text chunk and return True if a repetition loop is detected."""
        if not chunk:
            return False
        self._tail = (self._tail + chunk)[-self._window_chars :]
        self._chars_since_check += len(chunk)
        tail = self._tail
        n = len(tail)
        if n < self._min_total_chars or self._chars_since_check < self._check_stride:
            return False
        self._chars_since_check = 0
        max_p = min(self._max_period, n // self._long_block_min_repeats)
        for p in range(self._min_period, max_p + 1):
            if tail[-1] != tail[-1 - p] or tail[-2] != tail[-2 - p]:
                continue
            if p >= self._long_block_min_period:
                repeats = self._long_block_min_repeats
            else:
                repeats = max(self._min_repeats, (self._min_total_chars + p - 1) // p)
            needed = p * repeats
            if n < needed:
                continue
            unit = tail[-p:]
            if len(set(unit.strip())) < 4:
                continue
            if tail.endswith(unit * repeats):
                return True
        return False


@dataclass
class PlanState:
    """Structured step checklist updated by the agent's ``update_plan`` tool."""

    steps: list[dict[str, str]] = field(default_factory=list)

    def update(self, raw_steps: list[dict[str, Any]]) -> list[dict[str, str]]:
        """Validate and replace the current plan steps (capped at 20 steps)."""
        valid_statuses = {"pending", "in_progress", "done", "skipped", "failed"}
        cleaned: list[dict[str, str]] = []
        for item in raw_steps[:20]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()[:200]
            if not title:
                continue
            status = str(item.get("status") or "pending").strip().lower()
            if status not in valid_statuses:
                status = "pending"
            cleaned.append({"title": title, "status": status})
        self.steps = cleaned
        return list(self.steps)


class WorkspaceLockRegistry:
    """Per-workspace async mutex preventing concurrent agent mutations in the same repo."""

    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}

    def _get_lock(self, workspace_id: int) -> asyncio.Lock:
        lock = self._locks.get(workspace_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[workspace_id] = lock
        return lock

    @asynccontextmanager
    async def acquire(self, workspace_id: int) -> AsyncIterator[None]:
        """Acquire exclusive execution lock for ``workspace_id``."""
        lock = self._get_lock(workspace_id)
        async with lock:
            yield

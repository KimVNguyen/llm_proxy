"""Helper utilities for ChatTurnRunner context overflow parsing, metrics, and tool compaction."""

import json
import re
from typing import Any

_TERMINAL_WRITE_TOOLS = frozenset(
    {
        "patch_notebook_source",
        "save_notebook_source",
        "save_notebook_note",
        "patch_file",
        "write_file",
    }
)

_CONTEXT_LIMIT_RE = re.compile(
    r"available context size \((\d+) tokens\)", re.IGNORECASE
)


def _parse_exceeded_context_size(err_body: str) -> int | None:
    """Extract the upstream runtime n_ctx from an HTTP 400 context-overflow payload."""
    try:
        parsed = json.loads(err_body)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        err_obj = (
            parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
        )
        err_type = str(err_obj.get("type", "") or "").lower()
        n_ctx = err_obj.get("n_ctx")
        if (
            isinstance(n_ctx, int)
            and n_ctx > 0
            and (
                "context" in err_type
                or "exceed" in str(err_obj.get("message", "")).lower()
            )
        ):
            return n_ctx
    match = _CONTEXT_LIMIT_RE.search(err_body)
    if match:
        val = int(match.group(1))
        if val > 0:
            return val
    return None


def _extract_usage_cached_tokens(usage: dict[str, Any] | None) -> int:
    """Extract cached prompt tokens from OpenAI usage.prompt_tokens_details."""
    if not isinstance(usage, dict):
        return 0
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        val = details.get("cached_tokens")
        if isinstance(val, int) and val > 0:
            return val
    return 0


def _format_turn_metrics(round_perfs: list[dict[str, Any]]) -> str:
    """Format aggregated prefill and decode performance metrics for a completed chat turn."""
    if not round_perfs:
        return ""
    prompt_n = 0
    prompt_ms = 0.0
    cache_n = 0
    pred_n = 0
    pred_ms = 0.0
    has_timings = False

    for perf in round_perfs:
        timings = perf.get("timings")
        if isinstance(timings, dict):
            has_timings = True
            prompt_n += int(timings.get("prompt_n") or 0)
            prompt_ms += float(timings.get("prompt_ms") or 0.0)
            round_cache = int(timings.get("cache_n") or 0)
            if round_cache <= 0:
                round_cache = _extract_usage_cached_tokens(perf.get("usage"))
            cache_n += round_cache
            pred_n += int(timings.get("predicted_n") or 0)
            pred_ms += float(timings.get("predicted_ms") or 0.0)

    if has_timings and (prompt_n > 0 or pred_n > 0):
        parts: list[str] = []
        if prompt_n > 0 or prompt_ms > 0:
            p_rate = (prompt_n / (prompt_ms / 1000.0)) if prompt_ms > 0 else 0.0
            cache_part = f", {cache_n:,} cached" if cache_n > 0 else ""
            parts.append(
                f"Prefill: {prompt_n:,} tok @ {p_rate:.1f} tok/s ({prompt_ms / 1000.0:.2f}s{cache_part})"
            )
        if pred_n > 0 or pred_ms > 0:
            d_rate = (pred_n / (pred_ms / 1000.0)) if pred_ms > 0 else 0.0
            parts.append(
                f"Decode: {pred_n:,} tok @ {d_rate:.1f} tok/s ({pred_ms / 1000.0:.2f}s)"
            )
        return " \u00b7 ".join(parts)

    # Wall-clock + OpenAI usage fallback when upstream does not emit llama.cpp timings
    ttft_ms = sum(float(p.get("ttft_ms") or 0.0) for p in round_perfs)
    decode_ms = sum(float(p.get("decode_ms") or 0.0) for p in round_perfs)
    u_prompt = 0
    u_comp = 0
    u_cached = 0
    for perf in round_perfs:
        usage = perf.get("usage")
        if isinstance(usage, dict):
            u_prompt += int(usage.get("prompt_tokens") or 0)
            u_comp += int(usage.get("completion_tokens") or 0)
            u_cached += _extract_usage_cached_tokens(usage)
    parts = []
    if ttft_ms > 0 or u_prompt > 0:
        tok_txt = f"{u_prompt:,} tok " if u_prompt > 0 else ""
        cache_part = f", {u_cached:,} cached" if u_cached > 0 else ""
        parts.append(f"Prefill: {tok_txt}({ttft_ms / 1000.0:.2f}s TTFT{cache_part})")
    if decode_ms > 0 or u_comp > 0:
        if u_comp > 0 and decode_ms > 0:
            rate = u_comp / (decode_ms / 1000.0)
            parts.append(
                f"Decode: {u_comp:,} tok @ {rate:.1f} tok/s ({decode_ms / 1000.0:.2f}s)"
            )
        elif u_comp > 0:
            parts.append(f"Decode: {u_comp:,} tok")
        else:
            parts.append(f"Decode: {decode_ms / 1000.0:.2f}s")
    return " \u00b7 ".join(parts)


def _compact_tool_args_dict(obj: dict[str, Any], max_arg_chars: int) -> dict[str, Any]:
    """Replace oversized string arguments in a tool arg dict with compact length stubs."""
    out = dict(obj)
    for key in ("new_text", "old_text", "content"):
        val = out.get(key)
        if isinstance(val, str) and len(val) > max_arg_chars:
            out[key] = f"<applied {len(val)} chars>"
    if isinstance(out.get("edits"), list):
        out["edits"] = [
            _compact_tool_args_dict(item, max_arg_chars)
            if isinstance(item, dict)
            else item
            for item in out["edits"]
        ]
    return out


def _compact_completed_tool_calls(
    round_calls: list[dict[str, Any]],
    traces: list[dict[str, Any]],
    *,
    max_arg_chars: int = 500,
) -> list[dict[str, Any]]:
    """Shrink oversized already-applied write arguments before sending the next LLM round."""
    trace_by_id = {str(t.get("id", "")): t for t in traces}
    compacted: list[dict[str, Any]] = []
    for call in round_calls:
        cid = str(call.get("id", ""))
        fn = call.get("function", {})
        name = str(fn.get("name", ""))
        tr = trace_by_id.get(cid)
        if (
            tr is not None
            and tr.get("status") == "ok"
            and name in _TERMINAL_WRITE_TOOLS
        ):
            raw_args = str(fn.get("arguments", "") or "{}")
            try:
                parsed = json.loads(raw_args)
            except (ValueError, TypeError):
                compacted.append(call)
                continue
            if isinstance(parsed, dict):
                shrunk = _compact_tool_args_dict(parsed, max_arg_chars)
                compacted.append(
                    {
                        **call,
                        "function": {
                            **fn,
                            "arguments": json.dumps(shrunk),
                        },
                    }
                )
                continue
        compacted.append(call)
    return compacted


def sort_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a deterministically sorted copy of OpenAI tool definitions for KV-cache stability."""
    return sorted(
        tools,
        key=lambda t: str(
            (t.get("function") or {}).get("name", "")
            if isinstance(t, dict)
            else ""
        ),
    )


def _compact_mid_turn_messages(
    messages: list[dict[str, Any]],
    *,
    target_tokens: int,
    max_old_tool_chars: int = 800,
) -> list[dict[str, Any]]:
    """Shrink oversized earlier tool-result messages during mid-turn context overflow.

    Preserves all system messages, the latest user message, and the final tool-result block
    so the model retains its immediate working state while fitting under ``target_tokens``.
    """
    if not messages:
        return []
    out = [dict(m) for m in messages]
    # Identify the last tool message index so we preserve the most recent tool round intact.
    last_tool_idx = -1
    for idx in range(len(out) - 1, -1, -1):
        if out[idx].get("role") == "tool":
            last_tool_idx = idx
            break
    # Find the start of the most recent contiguous tool-result block.
    recent_tool_start = last_tool_idx
    while recent_tool_start > 0 and out[recent_tool_start - 1].get("role") == "tool":
        recent_tool_start -= 1

    target_chars = max(2048, target_tokens * 4)

    def _total_chars(msgs: list[dict[str, Any]]) -> int:
        return sum(len(json.dumps(m, default=str)) for m in msgs)

    for idx, msg in enumerate(out):
        if _total_chars(out) <= target_chars:
            break
        if msg.get("role") == "tool" and idx < recent_tool_start:
            content = str(msg.get("content") or "")
            if len(content) > max_old_tool_chars:
                head = content[: max_old_tool_chars // 2]
                tail = content[-(max_old_tool_chars // 4) :]
                msg["content"] = (
                    f"{head}\n... [compacted {len(content)} chars for context budget] ...\n{tail}"
                )
        elif (
            msg.get("role") == "assistant"
            and isinstance(msg.get("tool_calls"), list)
            and idx < recent_tool_start
        ):
            new_calls: list[dict[str, Any]] = []
            for call in msg["tool_calls"]:
                fn = call.get("function") if isinstance(call, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    try:
                        parsed = json.loads(fn["arguments"])
                    except (ValueError, TypeError):
                        parsed = None
                    if isinstance(parsed, dict):
                        shrunk = _compact_tool_args_dict(parsed, 300)
                        new_calls.append(
                            {
                                **call,
                                "function": {
                                    **fn,
                                    "arguments": json.dumps(shrunk),
                                },
                            }
                        )
                        continue
                new_calls.append(call)
            msg["tool_calls"] = new_calls
    return out


class ThinkTagSplitter:
    """Incrementally splits inline ``<think>...</think>`` tags out of streamed content deltas."""

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""

    def feed(self, text: str) -> tuple[str, str]:
        """Consume a content chunk and return ``(content_delta, reasoning_delta)``."""
        if not text:
            return "", ""
        self._buf += text
        content_out: list[str] = []
        reasoning_out: list[str] = []

        while self._buf:
            tag = self._CLOSE_TAG if self._in_think else self._OPEN_TAG
            idx = self._buf.find(tag)
            if idx != -1:
                before = self._buf[:idx]
                if before:
                    (reasoning_out if self._in_think else content_out).append(before)
                self._buf = self._buf[idx + len(tag) :]
                self._in_think = not self._in_think
                continue
            # Hold back any suffix that could be a partial prefix of the target tag.
            hold = 0
            max_check = min(len(tag) - 1, len(self._buf))
            for k in range(max_check, 0, -1):
                if self._buf.endswith(tag[:k]):
                    hold = k
                    break
            emit = self._buf[: len(self._buf) - hold] if hold else self._buf
            self._buf = self._buf[len(self._buf) - hold :] if hold else ""
            if emit:
                (reasoning_out if self._in_think else content_out).append(emit)
            break
        return "".join(content_out), "".join(reasoning_out)

    def flush(self) -> tuple[str, str]:
        """Flush any buffered partial-tag tail at end of stream."""
        if not self._buf:
            return "", ""
        tail = self._buf
        self._buf = ""
        return ("", tail) if self._in_think else (tail, "")

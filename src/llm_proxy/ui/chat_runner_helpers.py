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
            cache_n += int(timings.get("cache_n") or 0)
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
    for perf in round_perfs:
        usage = perf.get("usage")
        if isinstance(usage, dict):
            u_prompt += int(usage.get("prompt_tokens") or 0)
            u_comp += int(usage.get("completion_tokens") or 0)
    parts = []
    if ttft_ms > 0 or u_prompt > 0:
        tok_txt = f"{u_prompt:,} tok " if u_prompt > 0 else ""
        parts.append(f"Prefill: {tok_txt}({ttft_ms / 1000.0:.2f}s TTFT)")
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

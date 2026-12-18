"""Shared text-patching engine, unified diff builders, and argument coercers."""

import difflib
import re
from collections.abc import Callable
from typing import Any

_TYPO_TRANS = str.maketrans(
    {
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u2014": "-",
        "\u2013": "-",
        "\u00a0": " ",
    }
)
_LINE_NUM_PREFIX_RE = re.compile(r"^\s*\d+:\s?")
_MAX_BATCH_EDITS = 50


def parse_optional_int(val: Any) -> int | None:
    """Safely coerce an optional integer tool parameter, returning None when absent or invalid."""
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def parse_optional_bool(val: Any) -> bool:
    """Safely coerce an optional boolean tool parameter, treating 'false'/'0'/None as False."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int | float):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _norm_typo_line(line: str) -> str:
    """Normalize typography (smart quotes, dashes) and collapse internal whitespace."""
    return re.sub(r"\s+", " ", line.translate(_TYPO_TRANS).strip())


def _strip_line_number_prefixes(text: str) -> str | None:
    """Strip accidental `N: ` prefixes if every non-empty line carries a line number."""
    lines = text.splitlines(keepends=True)
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty or not all(_LINE_NUM_PREFIX_RE.match(ln) for ln in non_empty):
        return None
    return "".join(_LINE_NUM_PREFIX_RE.sub("", ln, count=1) for ln in lines)


def _apply_line_span(
    src_lines: list[str], start_idx: int, end_idx: int, new_text: str
) -> str:
    """Replace 0-based line slice `src_lines[start_idx:end_idx]` with `new_text`."""
    replaced_had_nl = end_idx > start_idx and src_lines[end_idx - 1].endswith("\n")
    trailing_context = end_idx < len(src_lines)
    if new_text == "":
        new_block = ""
    elif new_text.endswith("\n") or not (replaced_had_nl or trailing_context):
        new_block = new_text
    else:
        new_block = f"{new_text}\n"
    return "".join(src_lines[:start_idx]) + new_block + "".join(src_lines[end_idx:])


def _closest_line_hint(src_lines: list[str], needle_text: str) -> str:
    """Locate the closest matching 1-based line span to aid fast self-correction."""
    if not src_lines or not needle_text.strip():
        return ""
    needle_lines = needle_text.splitlines()
    m = max(1, len(needle_lines))
    needle_norm = "\n".join(_norm_typo_line(ln) for ln in needle_lines)
    win_len = min(len(src_lines), m)
    best_ratio = 0.0
    best_start = 0
    for idx in range(len(src_lines) - win_len + 1):
        cand_norm = "\n".join(
            _norm_typo_line(ln) for ln in src_lines[idx : idx + win_len]
        )
        ratio = difflib.SequenceMatcher(None, needle_norm, cand_norm).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = idx
    if best_ratio < 0.25:
        return ""
    s_line = best_start + 1
    e_line = best_start + win_len
    excerpt = "\n".join(
        f"{ln_no}: {src_lines[ln_no - 1].rstrip()}"
        for ln_no in range(s_line, min(e_line, s_line + 11) + 1)
    )
    return (
        f" Closest match at lines {s_line}-{e_line} (similarity {best_ratio:.0%}):\n"
        f"{excerpt}\nRetry with start_line={s_line}, end_line={e_line} and new_text."
    )


def _find_contiguous_matches(
    src_lines: list[str],
    old_lines: list[str],
    norm_fn: Callable[[str], str],
) -> list[tuple[int, int]]:
    m = len(old_lines)
    if m == 0 or m > len(src_lines):
        return []
    target = [norm_fn(ln) for ln in old_lines]
    return [
        (i, i + m)
        for i in range(len(src_lines) - m + 1)
        if [norm_fn(ln) for ln in src_lines[i : i + m]] == target
    ]


def _find_blank_agnostic_matches(
    src_lines: list[str],
    old_lines: list[str],
) -> list[tuple[int, int]]:
    target_ne = [_norm_typo_line(ln) for ln in old_lines if _norm_typo_line(ln)]
    if not target_ne:
        return []
    ne_indices = [idx for idx, ln in enumerate(src_lines) if _norm_typo_line(ln)]
    ne_vals = [_norm_typo_line(src_lines[idx]) for idx in ne_indices]
    m = len(target_ne)
    if m > len(ne_vals):
        return []
    return [
        (ne_indices[k], ne_indices[k + m - 1] + 1)
        for k in range(len(ne_vals) - m + 1)
        if ne_vals[k : k + m] == target_ne
    ]


def _resolve_text_patch(
    content: str,
    *,
    old_text: str = "",
    new_text: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    replace_all: bool = False,
) -> tuple[str, str]:
    """Resolve a full-file, line-range, or cascading tolerant patch uniquely."""
    if replace_all:
        return new_text, "replace_all"

    src_lines = content.splitlines(keepends=True)

    if start_line is not None or end_line is not None:
        if start_line is None:
            raise ValueError("start_line is required when end_line is provided")
        if not src_lines:
            raise ValueError(
                "Cannot apply line-range patch to empty content; pass replace_all=true with new_text"
            )
        resolved_end = end_line if end_line is not None else start_line
        if start_line < 1 or start_line > len(src_lines) or resolved_end < start_line:
            raise ValueError(
                f"Line range {start_line}-{resolved_end} out of bounds (content has {len(src_lines)} lines)"
            )
        resolved_end = min(resolved_end, len(src_lines))
        if not old_text:
            return _apply_line_span(
                src_lines, start_line - 1, resolved_end, new_text
            ), "line_range"
        scoped_slice = "".join(src_lines[start_line - 1 : resolved_end])
        updated_slice, _ = _resolve_text_patch(
            scoped_slice,
            old_text=old_text,
            new_text=new_text,
        )
        prefix = "".join(src_lines[: start_line - 1])
        suffix = "".join(src_lines[resolved_end:])
        return f"{prefix}{updated_slice}{suffix}", "line_range"

    if not old_text:
        raise ValueError(
            f"No patch target specified (content has {len(src_lines)} lines): set "
            "replace_all=true to replace the entire content with new_text, OR provide "
            f"start_line=1 and end_line={max(1, len(src_lines))} (or a narrower line range), "
            "OR provide old_text (or an edits array)."
        )

    exact_count = content.count(old_text)
    if exact_count == 1:
        return content.replace(old_text, new_text, 1), "exact"
    if exact_count > 1:
        raise ValueError(
            "old_text matched multiple times; provide start_line/end_line or more surrounding context"
        )

    cleaned_old = old_text
    stripped = _strip_line_number_prefixes(old_text)
    if stripped is not None:
        cleaned_old = stripped
        strip_count = content.count(cleaned_old)
        if strip_count == 1:
            return content.replace(cleaned_old, new_text, 1), "line_numbers_stripped"
        if strip_count > 1:
            raise ValueError(
                "old_text matched multiple times; provide start_line/end_line or more surrounding context"
            )

    old_lines = cleaned_old.splitlines()
    ws_matches = _find_contiguous_matches(
        src_lines, old_lines, lambda ln: ln.rstrip("\r\n ")
    )
    if len(ws_matches) == 1:
        s_idx, e_idx = ws_matches[0]
        return _apply_line_span(
            src_lines, s_idx, e_idx, new_text
        ), "whitespace_normalized"
    if len(ws_matches) > 1:
        spans = ", ".join(f"{s + 1}-{e}" for s, e in ws_matches[:5])
        raise ValueError(
            f"old_text matched multiple times (lines {spans}); provide start_line/end_line"
        )

    typo_matches = _find_contiguous_matches(src_lines, old_lines, _norm_typo_line)
    if not typo_matches:
        typo_matches = _find_blank_agnostic_matches(src_lines, old_lines)
    if len(typo_matches) == 1:
        s_idx, e_idx = typo_matches[0]
        return _apply_line_span(
            src_lines, s_idx, e_idx, new_text
        ), "typography_normalized"
    if len(typo_matches) > 1:
        spans = ", ".join(f"{s + 1}-{e}" for s, e in typo_matches[:5])
        raise ValueError(
            f"old_text matched multiple times (lines {spans}); provide start_line/end_line"
        )

    if len(cleaned_old.strip()) >= 24 and src_lines:
        m = max(1, len(old_lines))
        needle_norm = "\n".join(_norm_typo_line(ln) for ln in old_lines)
        win_lens = (
            sorted({k for k in (m - 1, m, m + 1) if 1 <= k <= len(src_lines)})
            if m >= 3
            else ([m] if m <= len(src_lines) else [])
        )
        scored_spans: list[tuple[float, int, int]] = []
        for wlen in win_lens:
            for idx in range(len(src_lines) - wlen + 1):
                cand_norm = "\n".join(
                    _norm_typo_line(ln) for ln in src_lines[idx : idx + wlen]
                )
                len_ratio = len(needle_norm) / max(1, len(cand_norm))
                if not (0.7 <= len_ratio <= 1.35):
                    continue
                ratio = difflib.SequenceMatcher(None, needle_norm, cand_norm).ratio()
                if ratio >= 0.75:
                    scored_spans.append((ratio, idx, idx + wlen))
        if scored_spans:
            scored_spans.sort(key=lambda item: item[0], reverse=True)
            best_score, best_s, best_e = scored_spans[0]
            second_score = 0.0
            for score, s_idx, e_idx in scored_spans[1:]:
                if max(best_s, s_idx) >= min(best_e, e_idx):
                    second_score = score
                    break
            if best_score >= 0.88 and (best_score - second_score) >= 0.05:
                return _apply_line_span(
                    src_lines, best_s, best_e, new_text
                ), "fuzzy_block"

    raise ValueError(
        f"old_text not found in source content.{_closest_line_hint(src_lines, cleaned_old)}"
    )


def _is_title_only_rename(
    new_title: str | None,
    *,
    old_text: str = "",
    new_text: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> bool:
    """Return True when only a title rename was requested without any content patch."""
    return (
        bool(new_title and new_title.strip())
        and not old_text
        and not new_text
        and start_line is None
        and end_line is None
        and edits is None
        and not replace_all
    )


def _resolve_multi_text_patch(
    content: str,
    *,
    edits: list[dict[str, Any]] | None = None,
    old_text: str = "",
    new_text: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    replace_all: bool = False,
) -> tuple[str, str]:
    """Resolve a full-content, single-hunk, or atomic batched non-overlapping patch cleanly."""
    if replace_all and edits is None:
        return new_text, "replace_all"
    if edits is None:
        return _resolve_text_patch(
            content,
            old_text=old_text,
            new_text=new_text,
            start_line=start_line,
            end_line=end_line,
            replace_all=replace_all,
        )
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty list of edit objects")
    if len(edits) > _MAX_BATCH_EDITS:
        raise ValueError(f"Too many edits in single batch (max {_MAX_BATCH_EDITS})")
    for idx, item in enumerate(edits, start=1):
        if not isinstance(item, dict):
            raise TypeError(f"Edit #{idx} must be an object")

    parsed_starts = [parse_optional_int(item.get("start_line")) for item in edits]
    if all(s is not None for s in parsed_starts):
        src_lines = content.splitlines(keepends=True)
        total_lines = len(src_lines)
        if total_lines == 0:
            raise ValueError(
                "Cannot apply line-range edits to empty content; pass replace_all=true with new_text"
            )
        range_specs: list[tuple[int, int, str, str]] = []
        for idx, (item, s_val) in enumerate(
            zip(edits, parsed_starts, strict=True), start=1
        ):
            assert s_val is not None
            raw_end = item.get("end_line")
            e_val = (
                parse_optional_int(raw_end)
                if raw_end is not None and raw_end != ""
                else s_val
            )
            if e_val is None:
                raise ValueError(f"Edit #{idx} has invalid end_line")
            if s_val < 1 or s_val > total_lines or e_val < s_val:
                raise ValueError(
                    f"Edit #{idx} line range {s_val}-{e_val} out of bounds (content has {total_lines} lines)"
                )
            e_val = min(e_val, total_lines)
            range_specs.append(
                (
                    s_val,
                    e_val,
                    str(item.get("old_text", "") or ""),
                    str(item.get("new_text", "") or ""),
                )
            )
        asc = sorted(range_specs, key=lambda spec: (spec[0], spec[1]))
        for i in range(len(asc) - 1):
            if asc[i][1] >= asc[i + 1][0]:
                raise ValueError(
                    f"Overlapping line ranges in edits ({asc[i][0]}-{asc[i][1]} and {asc[i + 1][0]}-{asc[i + 1][1]})"
                )
        current = content
        for s_val, e_val, edit_old, edit_new in sorted(
            range_specs, key=lambda spec: spec[0], reverse=True
        ):
            current, _ = _resolve_text_patch(
                current,
                old_text=edit_old,
                new_text=edit_new,
                start_line=s_val,
                end_line=e_val,
            )
        return current, f"batch_line_range({len(edits)})"

    current = content
    for idx, item in enumerate(edits, start=1):
        try:
            current, _ = _resolve_text_patch(
                current,
                old_text=str(item.get("old_text", "") or ""),
                new_text=str(item.get("new_text", "") or ""),
                start_line=parse_optional_int(item.get("start_line")),
                end_line=parse_optional_int(item.get("end_line")),
            )
        except ValueError as exc:
            raise ValueError(f"Edit #{idx} failed: {exc}") from exc
    return current, f"batch({len(edits)})"


def _build_unified_diff(
    old_content: str,
    new_content: str,
    *,
    fromfile: str,
    tofile: str,
    context_lines: int = 2,
) -> str:
    """Return a complete unified diff string between old and new text without truncation."""
    return "\n".join(
        difflib.unified_diff(
            old_content.splitlines(),
            new_content.splitlines(),
            fromfile=fromfile,
            tofile=tofile,
            lineterm="",
            n=context_lines,
        )
    )


def _format_fallback_diff(
    header: str,
    *,
    old_text: str = "",
    new_text: str = "",
    edits: list[dict[str, Any]] | None = None,
) -> str:
    """Format a complete line-by-line diff preview when unified diff cannot be computed."""
    lines = [header]
    if edits and isinstance(edits, list):
        for item in edits:
            if not isinstance(item, dict):
                continue
            item_old = str(item.get("old_text", "") or "")
            item_new = str(item.get("new_text", "") or "")
            if item_old:
                lines.extend(f"-{line}" for line in item_old.splitlines())
            if item_new:
                lines.extend(f"+{line}" for line in item_new.splitlines())
        return "\n".join(lines)
    if old_text:
        lines.extend(f"-{line}" for line in old_text.splitlines())
    if new_text:
        lines.extend(f"+{line}" for line in new_text.splitlines())
    return "\n".join(lines)

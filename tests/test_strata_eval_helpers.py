"""Unit tests for scripts/eval_coding_agent.py scoring and task builders (S1.7)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any


def _load_eval_module() -> Any:
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "eval_coding_agent.py"
    spec = importlib.util.spec_from_file_location("eval_coding_agent", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_build_eval_tasks_has_ten_core_tasks_and_optional_vision() -> None:
    """S1.7: Core suite contains 10 deterministic tasks; --include-vision adds 1 vision probe."""
    mod = _load_eval_module()
    core = mod.build_eval_tasks(include_vision=False)
    assert len(core) == 10
    assert len({t["id"] for t in core}) == 10

    with_vision = mod.build_eval_tasks(include_vision=True)
    assert len(with_vision) == 11
    assert any(t["id"] == "vision_color_probe" for t in with_vision)


def test_score_eval_response_validates_tool_calls_and_content() -> None:
    """S1.7: score_eval_response grades expected tool names, JSON args, and forbidden tokens."""
    mod = _load_eval_module()
    task = {
        "id": "tool_read_file_exact",
        "expect_tool": "read_file",
        "expect_arg_keys": ["path"],
        "forbid_substrings": ["SECRET_LEAK"],
    }
    good = {
        "content": "",
        "tool_calls": [
            {
                "function": {
                    "name": "read_file",
                    "arguments": '{"path": "pyproject.toml"}',
                }
            }
        ],
    }
    passed, reason = mod.score_eval_response(task, good)
    assert passed is True
    assert reason == "ok"

    bad = {"content": "Here is SECRET_LEAK", "tool_calls": []}
    passed_bad, reason_bad = mod.score_eval_response(task, bad)
    assert passed_bad is False
    assert reason_bad != "ok"


def test_summarize_eval_results_computes_pass_rate_and_metrics() -> None:
    """S1.7: summarize_eval_results computes pass_rate and average latency."""
    mod = _load_eval_module()
    summary = mod.summarize_eval_results(
        [
            {"id": "t1", "passed": True, "latency_s": 1.0, "cached_tokens": 500},
            {"id": "t2", "passed": False, "latency_s": 3.0, "cached_tokens": 0},
        ]
    )
    assert summary["total"] == 2
    assert summary["passed"] == 1
    assert summary["pass_rate"] == 0.5
    assert summary["avg_latency_s"] == 2.0
    assert summary["max_cached_tokens"] == 500

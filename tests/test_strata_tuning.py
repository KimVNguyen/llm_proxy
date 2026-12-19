"""Unit tests for Epic 1 (S1.2–S1.6): Strata timeout, metrics, KV-prefix, mid-turn compaction, and parser hardening."""

from __future__ import annotations

import json

import httpx
import pytest

from llm_proxy.config import Settings
from llm_proxy.server import create_app
from llm_proxy.ui.chat_runner_helpers import (
    ThinkTagSplitter,
    _compact_mid_turn_messages,
    _format_turn_metrics,
    sort_openai_tools,
)
from llm_proxy.ui.mcp_tools import ToolCallAccumulator, repair_tool_json_arguments


def test_server_uses_configured_upstream_read_timeout() -> None:
    """S1.2: create_app configures the upstream httpx client with upstream_read_timeout_seconds."""
    settings = Settings(_env_file=None, upstream_read_timeout_seconds=420.0)
    app = create_app(settings=settings)
    client: httpx.AsyncClient = app.state.http_client
    assert client.timeout.read == 420.0
    assert client.timeout.connect == 10.0


def test_format_turn_metrics_parses_openai_cached_tokens_fallback() -> None:
    """S1.3: _format_turn_metrics reports usage.prompt_tokens_details.cached_tokens when timings absent."""
    metrics = _format_turn_metrics(
        [
            {
                "timings": None,
                "usage": {
                    "prompt_tokens": 12000,
                    "completion_tokens": 250,
                    "prompt_tokens_details": {"cached_tokens": 9500},
                },
                "ttft_ms": 1500.0,
                "decode_ms": 2500.0,
            }
        ]
    )
    assert "12,000 tok" in metrics
    assert "9,500 cached" in metrics
    assert "250 tok @ 100.0 tok/s" in metrics


def test_format_turn_metrics_falls_back_to_usage_cached_when_timings_cache_zero() -> None:
    """S1.3: When timings omit cache_n, usage.prompt_tokens_details.cached_tokens is used."""
    metrics = _format_turn_metrics(
        [
            {
                "timings": {
                    "prompt_n": 1000,
                    "prompt_ms": 2000.0,
                    "cache_n": 0,
                    "predicted_n": 100,
                    "predicted_ms": 1000.0,
                },
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 100,
                    "prompt_tokens_details": {"cached_tokens": 800},
                },
                "ttft_ms": 2000.0,
                "decode_ms": 1000.0,
            }
        ]
    )
    assert "800 cached" in metrics


def test_sort_openai_tools_is_deterministic() -> None:
    """S1.4: OpenAI tool definitions are sorted deterministically by function name for KV-cache stability."""
    tools = [
        {"type": "function", "function": {"name": "write_file"}},
        {"type": "function", "function": {"name": "grep_files"}},
        {"type": "function", "function": {"name": "read_file"}},
    ]
    sorted_tools = sort_openai_tools(tools)
    assert [t["function"]["name"] for t in sorted_tools] == [
        "grep_files",
        "read_file",
        "write_file",
    ]


def test_compact_mid_turn_messages_shrinks_old_tool_outputs_preserving_recent() -> None:
    """S1.5: Mid-turn compaction shrinks earlier large tool results while keeping system and latest round."""
    big_output = "x" * 20000
    recent_output = "recent important test failure output"
    messages = [
        {"role": "system", "content": "You are a coding agent."},
        {"role": "user", "content": "Fix the bug."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": big_output},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "run_command", "arguments": '{"command": "pytest"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_2", "content": recent_output},
    ]
    compacted = _compact_mid_turn_messages(messages, target_tokens=1000)
    assert compacted[0] == messages[0]
    assert compacted[1] == messages[1]
    assert len(compacted[3]["content"]) < len(big_output)
    assert "compacted" in compacted[3]["content"].lower()
    assert compacted[5]["content"] == recent_output


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", {}),
        ('{"path": "a.py",}', {"path": "a.py"}),
        ('```json\n{"path": "a.py"}\n```', {"path": "a.py"}),
        ('{"path": "a.py", "start": 1', {"path": "a.py", "start": 1}),
    ],
)
def test_repair_tool_json_arguments_recovers_common_malformed_json(
    raw: str, expected: dict[str, object]
) -> None:
    """S1.6: repair_tool_json_arguments repairs trailing commas, code fences, and unclosed braces."""
    repaired = repair_tool_json_arguments(raw)
    assert json.loads(repaired) == expected


def test_tool_call_accumulator_repairs_streamed_arguments() -> None:
    """S1.6: ToolCallAccumulator.finalize repairs mildly malformed streamed tool JSON."""
    acc = ToolCallAccumulator()
    acc.feed_delta(
        [
            {
                "index": 0,
                "id": "call_abc",
                "function": {"name": "read_file", "arguments": '{"path": "foo.py",'},
            }
        ]
    )
    acc.feed_delta([{"index": 0, "function": {"arguments": "}"}}])
    calls = acc.finalize()
    assert len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "foo.py"}


def test_think_tag_splitter_separates_inline_think_blocks_across_chunks() -> None:
    """S1.6: ThinkTagSplitter routes inline <think>...</think> across chunk boundaries to reasoning."""
    splitter = ThinkTagSplitter()
    chunks = ["<thi", "nk>let me ", "check</th", "ink>Final answer."]
    content_out: list[str] = []
    reasoning_out: list[str] = []
    for chunk in chunks:
        c, r = splitter.feed(chunk)
        if c:
            content_out.append(c)
        if r:
            reasoning_out.append(r)
    c_tail, r_tail = splitter.flush()
    if c_tail:
        content_out.append(c_tail)
    if r_tail:
        reasoning_out.append(r_tail)
    assert "".join(reasoning_out) == "let me check"
    assert "".join(content_out) == "Final answer."


@pytest.mark.asyncio
async def test_compaction_offload_uses_configured_local_model_when_online() -> None:
    """S1.8: _resolve_compaction_target routes compaction to agent_compaction_model when online."""
    from llm_proxy.db import NodeSelector
    from llm_proxy.models import InstanceUpsertRequest, NodeUpsertRequest
    from llm_proxy.ui.chat_runner import ChatTurnRunner
    from llm_proxy.ui.chat_service import ChatStreamManager
    from llm_proxy.upstream import UpstreamTarget
    from tests.conftest import FakeDatabase, FakePowerManager

    db = FakeDatabase()
    await db.upsert_node(
        "bosgame-local",
        NodeUpsertRequest(
            host="127.0.0.1",
            llm_base_url="http://127.0.0.1:8089",
            power_mode="always_on",
        ),
        "02:00:00:00:00:01",
    )
    db.nodes["bosgame-local"] = db.nodes["bosgame-local"].model_copy(
        update={"state": "online"}
    )
    await db.upsert_instance(
        "llama-chunker",
        InstanceUpsertRequest(
            node_name="bosgame-local",
            llm_base_url="http://127.0.0.1:8089",
            model_name="gemma-4-e2b-it",
            models=["gemma-4-e2b-it"],
        ),
    )
    settings = Settings(
        _env_file=None,
        agent_compaction_model="gemma-4-e2b-it",
        allow_loopback_upstreams=True,
    )
    runner = ChatTurnRunner(
        db=db,
        power_manager=FakePowerManager(db),
        selector=NodeSelector(db),
        settings=settings,
        chat_manager=ChatStreamManager(),
        app_state=type("S", (), {})(),
        http_client=None,
    )
    fallback = UpstreamTarget(
        target_url="http://192.168.1.50:8080/v1/chat/completions",
        auth_header="Bearer main-key",
        clean_model="qwen4-35b",
        upstream_model="qwen4-35b",
    )
    url, hdrs, model = await runner._resolve_compaction_target(
        fallback_target=fallback,
        fallback_headers={"Content-Type": "application/json", "Authorization": "Bearer main-key"},
    )
    assert url == "http://127.0.0.1:8089/v1/chat/completions"
    assert model == "gemma-4-e2b-it"
    assert hdrs["Content-Type"] == "application/json"


@pytest.mark.asyncio
async def test_compaction_offload_falls_back_when_unset_or_offline() -> None:
    """S1.8: _resolve_compaction_target falls back to main target when agent_compaction_model is empty."""
    from llm_proxy.db import NodeSelector
    from llm_proxy.ui.chat_runner import ChatTurnRunner
    from llm_proxy.ui.chat_service import ChatStreamManager
    from llm_proxy.upstream import UpstreamTarget
    from tests.conftest import FakeDatabase, FakePowerManager

    db = FakeDatabase()
    settings = Settings(_env_file=None, agent_compaction_model="")
    runner = ChatTurnRunner(
        db=db,
        power_manager=FakePowerManager(db),
        selector=NodeSelector(db),
        settings=settings,
        chat_manager=ChatStreamManager(),
        app_state=type("S", (), {})(),
        http_client=None,
    )
    fallback = UpstreamTarget(
        target_url="http://192.168.1.50:8080/v1/chat/completions",
        auth_header=None,
        clean_model="qwen4-35b",
        upstream_model="qwen4-35b",
    )
    url, _hdrs, model = await runner._resolve_compaction_target(
        fallback_target=fallback,
        fallback_headers={"Content-Type": "application/json"},
    )
    assert url == fallback.target_url
    assert model == "qwen4-35b"


@pytest.mark.asyncio
async def test_build_api_messages_enforces_strict_role_alternation_after_stopped_turns() -> None:
    """Regression for chat id 97: stopped/failed assistant turns must not leave consecutive user turns."""
    from llm_proxy.db import NodeSelector
    from llm_proxy.ui.chat_runner import ChatTurnRunner
    from llm_proxy.ui.chat_service import ChatStreamManager
    from tests.conftest import FakeDatabase, FakePowerManager

    db = FakeDatabase()
    conv = await db.create_conversation(title="Chat 97", model="gemma-4-e2b-it")
    await db.add_chat_message(conv.id, role="user", content="Prompt 1", status="completed")
    await db.add_chat_message(conv.id, role="assistant", content="Reply 1", status="completed")
    await db.add_chat_message(conv.id, role="user", content="Prompt 2", status="completed")
    await db.add_chat_message(conv.id, role="assistant", content="Partial...", status="stopped")
    await db.add_chat_message(conv.id, role="user", content="Prompt 2", status="completed")
    await db.add_chat_message(conv.id, role="assistant", content="Upstream HTTP 400", status="failed")
    await db.add_chat_message(conv.id, role="user", content="Prompt 2 tweaked", status="completed")
    pending = await db.add_chat_message(conv.id, role="assistant", content="", status="streaming")

    settings = Settings(_env_file=None)
    runner = ChatTurnRunner(
        db=db,
        power_manager=FakePowerManager(db),
        selector=NodeSelector(db),
        settings=settings,
        chat_manager=ChatStreamManager(),
        app_state=type("S", (), {})(),
        http_client=None,
    )
    msgs, _ = await runner._build_api_messages(
        conv_id=conv.id,
        assistant_id=pending.id,
        system_prompt="Be helpful.",
        conv_summary="Prior summary.",
        chosen_model="gemma-4-e2b-it",
        instance=None,
        client=None,  # type: ignore[arg-type]
        job=None,  # type: ignore[arg-type]
        target=None,  # type: ignore[arg-type]
        headers={},
        conv_summary_through=0,
    )

    roles = [m["role"] for m in msgs]
    assert roles == ["system", "system", "user", "assistant", "user"], f"Unexpected roles: {roles}"
    assert msgs[0]["content"] == "Be helpful."
    assert "Prior summary." in msgs[1]["content"]
    assert "Prompt 2" in msgs[4]["content"]
    assert "Prompt 2 tweaked" in msgs[4]["content"]
    assert msgs[4]["content"].count("Prompt 2") == 2  # Prompt 2 + Prompt 2 tweaked, duplicate deduped!


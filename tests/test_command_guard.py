"""Unit tests for the Bosgame AI Command Safety Gate."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from llm_proxy.config import Settings
from llm_proxy.models import InstanceRecord, NodeRecord
from llm_proxy.ui.command_guard import (
    evaluate_command_safety,
    parse_guard_verdict,
)
from tests.conftest import FakeDatabase, FakePowerManager


def _make_bosgame_db() -> FakeDatabase:
    db = FakeDatabase()
    now = datetime(2026, 12, 18, tzinfo=UTC)
    db.nodes["bosgame"] = NodeRecord(
        node_name="bosgame",
        host="127.0.0.1",
        mac_address="02:00:00:00:00:01",
        broadcast_ip="192.168.1.255",
        wol_port=9,
        power_type="always_on",
        llm_base_url="http://127.0.0.1:8089",
        health_path="/health",
        max_active=2,
        max_queued=4,
        idle_seconds=300,
        state="online",
        last_activity_at=now,
        created_at=now,
        updated_at=now,
    )
    db.instances["bosgame-embed"] = InstanceRecord(
        instance_name="bosgame-embed",
        node_name="bosgame",
        backend_type="llama_cpp",
        llm_base_url="http://127.0.0.1:8088",
        model_name="nomic-embed-text",
        models=["nomic-embed-text"],
        enabled=True,
        created_at=now,
        updated_at=now,
    )
    db.instances["bosgame-chunker"] = InstanceRecord(
        instance_name="bosgame-chunker",
        node_name="bosgame",
        backend_type="llama_cpp",
        llm_base_url="http://127.0.0.1:8089",
        model_name="qwen3-4b-instruct",
        models=["qwen3-4b-instruct"],
        enabled=True,
        created_at=now,
        updated_at=now,
    )
    return db


def test_parse_guard_verdict_handles_json_and_fails_closed() -> None:
    """Valid JSON verdicts parse cleanly; malformed or missing fields fail closed as dangerous."""
    safe_v = parse_guard_verdict('{"dangerous": false, "reason": "Read-only git status."}')
    assert safe_v.dangerous is False
    assert "Read-only" in safe_v.reason

    fenced = parse_guard_verdict('```json\n{"dangerous": true, "reason": "Deletes files"}\n```')
    assert fenced.dangerous is True
    assert "Deletes files" in fenced.reason

    bad = parse_guard_verdict("I think this is totally safe!")
    assert bad.dangerous is True
    assert bad.reason


@pytest.mark.asyncio
async def test_evaluate_command_safety_selects_bosgame_chat_instance() -> None:
    """Bosgame gate skips embed-only instances, calls bosgame-chunker, and returns verdict."""
    db = _make_bosgame_db()
    pm = FakePowerManager(db)
    settings = Settings(_env_file=None, allow_loopback_upstreams=True)
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "qwen3-4b-instruct"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"dangerous": false, "reason": "Runs pytest unit tests."}'
                        }
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        verdict = await evaluate_command_safety(
            command="pytest -q tests/test_db.py",
            workspace_root="/workspace/app",
            db=db,
            power_manager=pm,
            settings=settings,
            http_client=client,
        )

    assert verdict.dangerous is False
    assert "pytest" in verdict.reason.lower()
    assert seen_urls == ["http://127.0.0.1:8089/v1/chat/completions"]


@pytest.mark.asyncio
async def test_evaluate_command_safety_fails_closed_on_error_or_destructive() -> None:
    """Destructive commands and upstream errors always fail closed (dangerous=True)."""
    db = _make_bosgame_db()
    pm = FakePowerManager(db)
    settings = Settings(_env_file=None, allow_loopback_upstreams=True)

    called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500, json={"error": "upstream down"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        # Destructive command short-circuits without even trusting LLM
        v_dest = await evaluate_command_safety(
            command="rm -rf /tmp/something",
            workspace_root="/workspace/app",
            db=db,
            power_manager=pm,
            settings=settings,
            http_client=client,
        )
        assert v_dest.dangerous is True
        assert called is False

        # Non-destructive command fails closed when bosgame errors
        v_err = await evaluate_command_safety(
            command="pip install flask",
            workspace_root="/workspace/app",
            db=db,
            power_manager=pm,
            settings=settings,
            http_client=client,
        )
        assert v_err.dangerous is True
        assert called is True


@pytest.mark.asyncio
async def test_chat_runner_bosgame_gate_auto_approves_safe_and_prompts_dangerous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ChatTurnRunner auto-approves safe Bosgame verdicts and prompts user on dangerous ones."""
    from llm_proxy.db import NodeSelector
    from llm_proxy.ui.chat_runner import ChatTurnRunner
    from llm_proxy.ui.chat_service import ChatStreamJob, ChatStreamManager
    from llm_proxy.ui.command_guard import CommandSafetyVerdict

    db = _make_bosgame_db()
    pm = FakePowerManager(db)
    settings = Settings(
        _env_file=None,
        agent_workspace_root=str(tmp_path),
        agent_allow_terminal=True,
        agent_require_tool_approval=True,
        agent_command_guard_enabled=True,
    )
    mgr = ChatStreamManager()
    async with httpx.AsyncClient() as http_client:
        runner = ChatTurnRunner(
            db=db,
            power_manager=pm,
            selector=NodeSelector(db),
            chat_manager=mgr,
            settings=settings,
            app_state=None,
            http_client=http_client,
        )

        prompts: list[str] = []

        async def _fake_request_approval(self, **kwargs: Any) -> tuple[bool, str]:
            prompts.append(str(kwargs.get("guard_reason") or ""))
            return False, ""

        monkeypatch.setattr(ChatTurnRunner, "_request_tool_approval", _fake_request_approval)

        async def _fake_eval_safe(**kwargs: Any) -> CommandSafetyVerdict:
            return CommandSafetyVerdict(dangerous=False, reason="Read-only git status")

        monkeypatch.setattr("llm_proxy.ui.command_guard.evaluate_command_safety", _fake_eval_safe)

        job = ChatStreamJob(message_id=1)
        conv = await db.create_conversation(title="Test", model="strata::qwen")
        msg = await db.add_chat_message(conv.id, role="assistant", content="")
        ws = await db.create_workspace(name="proj", root_path=str(tmp_path))

        approved, _ = await runner._evaluate_command_gate(
            job=job,
            node=db.nodes["bosgame"],
            assistant_msg=msg,
            args={"command": "git status"},
            notebook_id=None,
            workspace_id=ws.id,
            workspace_root=str(tmp_path),
            http_client=http_client,
            flush_partial=lambda *a, **k: None,  # type: ignore[arg-type]
        )
        assert approved is True
        assert prompts == []

        async def _fake_eval_danger(**kwargs: Any) -> CommandSafetyVerdict:
            return CommandSafetyVerdict(dangerous=True, reason="Installs external package")

        monkeypatch.setattr("llm_proxy.ui.command_guard.evaluate_command_safety", _fake_eval_danger)

        approved2, _ = await runner._evaluate_command_gate(
            job=job,
            node=db.nodes["bosgame"],
            assistant_msg=msg,
            args={"command": "pip install requests"},
            notebook_id=None,
            workspace_id=ws.id,
            workspace_root=str(tmp_path),
            http_client=http_client,
            flush_partial=lambda *a, **k: None,  # type: ignore[arg-type]
        )
        assert approved2 is False
        assert prompts == ["Installs external package"]

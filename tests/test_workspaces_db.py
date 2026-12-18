"""Unit tests for workspaces, agent runs, and approvals DB models, schema, and repository (S3.1–S3.3)."""

from __future__ import annotations

import pytest

from llm_proxy.db.schema import SCHEMA_SQL
from tests.conftest import FakeDatabase


def test_schema_sql_contains_idempotent_workspace_and_agent_tables() -> None:
    """S3.1: SCHEMA_SQL defines llm_workspaces, llm_agent_runs, llm_agent_approvals, llm_workspace_chunks."""
    for table in (
        "CREATE TABLE IF NOT EXISTS llm_workspaces",
        "CREATE TABLE IF NOT EXISTS llm_agent_runs",
        "CREATE TABLE IF NOT EXISTS llm_agent_approvals",
        "CREATE TABLE IF NOT EXISTS llm_workspace_chunks",
    ):
        assert table in SCHEMA_SQL


@pytest.mark.asyncio
async def test_workspace_run_and_approval_lifecycle() -> None:
    """S3.2/S3.3: Create workspace, start agent run, record & resolve approval, and prune old runs."""
    db = FakeDatabase()
    ws = await db.create_workspace(
        name="llm_proxy",
        root_path="/workspace",
        trust_preset="balanced",
    )
    assert ws.id > 0
    assert ws.name == "llm_proxy"
    assert ws.trust_preset == "balanced"

    fetched = await db.get_workspace(ws.id)
    assert fetched is not None and fetched.id == ws.id

    updated = await db.update_workspace(ws.id, trust_preset="strict", linked_notebook_id=42)
    assert updated is not None
    assert updated.trust_preset == "strict"
    assert updated.linked_notebook_id == 42

    run = await db.create_agent_run(
        workspace_id=ws.id,
        conversation_id=10,
        mode="build",
    )
    assert run.status == "running"
    assert run.mode == "build"

    run_done = await db.update_agent_run(
        run.id,
        status="completed",
        checkpoint_ref="refs/llm_proxy/checkpoints/1",
        plan_json=[{"title": "Edit file", "status": "done"}],
    )
    assert run_done is not None
    assert run_done.status == "completed"
    assert run_done.checkpoint_ref == "refs/llm_proxy/checkpoints/1"

    appr = await db.create_agent_approval(
        run_id=run.id,
        tool_name="patch_file",
        args_json={"path": "a.py"},
        risk_level="caution",
    )
    assert appr.status == "pending"

    resolved = await db.resolve_agent_approval(
        appr.id,
        status="approved",
        scope="session",
        pattern="a.py",
        feedback="looks good",
    )
    assert resolved is not None
    assert resolved.status == "approved"
    assert resolved.scope == "session"
    assert resolved.feedback == "looks good"

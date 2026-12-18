"""PostgreSQL repository mixin for coding-agent workspaces, runs, and approvals (S3.1–S3.3)."""

from __future__ import annotations

import json
from typing import Any, Literal

from llm_proxy.models import AgentApprovalRecord, AgentRunRecord, WorkspaceRecord


class WorkspacesRepositoryMixin:
    """CRUD operations for ``llm_workspaces``, ``llm_agent_runs``, and ``llm_agent_approvals``."""

    def _require_pool(self) -> Any: ...

    async def create_workspace(
        self,
        *,
        name: str,
        root_path: str,
        trust_preset: Literal["strict", "balanced", "autonomous"] = "balanced",
        linked_notebook_id: int | None = None,
    ) -> WorkspaceRecord:
        """Create a new workspace record."""
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO llm_workspaces (name, root_path, trust_preset, linked_notebook_id)
                VALUES (%s, %s, %s, %s)
                RETURNING id, name, root_path, trust_preset, linked_notebook_id, created_at, updated_at
                """,
                (name.strip(), root_path.strip(), trust_preset, linked_notebook_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return WorkspaceRecord(
            id=int(row[0]),
            name=str(row[1]),
            root_path=str(row[2]),
            trust_preset=row[3],
            linked_notebook_id=int(row[4]) if row[4] is not None else None,
            created_at=row[5],
            updated_at=row[6],
        )

    async def list_workspaces(self, *, limit: int = 100) -> list[WorkspaceRecord]:
        """List registered workspaces ordered by most recently updated."""
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, name, root_path, trust_preset, linked_notebook_id, created_at, updated_at
                FROM llm_workspaces
                ORDER BY updated_at DESC, id DESC
                LIMIT %s
                """,
                (max(1, min(limit, 500)),),
            )
            rows = await cur.fetchall()
        return [
            WorkspaceRecord(
                id=int(r[0]),
                name=str(r[1]),
                root_path=str(r[2]),
                trust_preset=r[3],
                linked_notebook_id=int(r[4]) if r[4] is not None else None,
                created_at=r[5],
                updated_at=r[6],
            )
            for r in rows
        ]

    async def get_workspace(self, workspace_id: int) -> WorkspaceRecord | None:
        """Fetch a single workspace by ID."""
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, name, root_path, trust_preset, linked_notebook_id, created_at, updated_at
                FROM llm_workspaces
                WHERE id = %s
                """,
                (workspace_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return WorkspaceRecord(
            id=int(row[0]),
            name=str(row[1]),
            root_path=str(row[2]),
            trust_preset=row[3],
            linked_notebook_id=int(row[4]) if row[4] is not None else None,
            created_at=row[5],
            updated_at=row[6],
        )

    async def update_workspace(
        self,
        workspace_id: int,
        *,
        trust_preset: Literal["strict", "balanced", "autonomous"] | None = None,
        linked_notebook_id: int | None = None,
    ) -> WorkspaceRecord | None:
        """Update workspace trust preset or linked Notebook ID."""
        sets: list[str] = ["updated_at = NOW()"]
        params: list[Any] = []
        if trust_preset is not None:
            sets.append("trust_preset = %s")
            params.append(trust_preset)
        if linked_notebook_id is not None:
            sets.append("linked_notebook_id = %s")
            params.append(linked_notebook_id)
        params.append(workspace_id)
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE llm_workspaces
                SET {", ".join(sets)}
                WHERE id = %s
                RETURNING id, name, root_path, trust_preset, linked_notebook_id, created_at, updated_at
                """,
                tuple(params),
            )
            row = await cur.fetchone()
            await conn.commit()
        if row is None:
            return None
        return WorkspaceRecord(
            id=int(row[0]),
            name=str(row[1]),
            root_path=str(row[2]),
            trust_preset=row[3],
            linked_notebook_id=int(row[4]) if row[4] is not None else None,
            created_at=row[5],
            updated_at=row[6],
        )

    async def create_agent_run(
        self,
        *,
        workspace_id: int,
        conversation_id: int,
        mode: Literal["plan", "build", "ask"] = "build",
    ) -> AgentRunRecord:
        """Create a persisted coding-agent run."""
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO llm_agent_runs (workspace_id, conversation_id, mode, status)
                VALUES (%s, %s, %s, 'running')
                RETURNING id, workspace_id, conversation_id, mode, status, plan_json, checkpoint_ref, error, created_at, updated_at
                """,
                (workspace_id, conversation_id, mode),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return AgentRunRecord(
            id=int(row[0]),
            workspace_id=int(row[1]),
            conversation_id=int(row[2]),
            mode=row[3],
            status=row[4],
            plan_json=row[5] if isinstance(row[5], list) else [],
            checkpoint_ref=str(row[6] or ""),
            error=str(row[7] or ""),
            created_at=row[8],
            updated_at=row[9],
        )

    async def update_agent_run(
        self,
        run_id: int,
        *,
        status: Literal[
            "running", "awaiting_approval", "completed", "failed", "stopped"
        ]
        | None = None,
        plan_json: list[dict[str, Any]] | None = None,
        checkpoint_ref: str | None = None,
        error: str | None = None,
    ) -> AgentRunRecord | None:
        """Update agent run status, plan steps, checkpoint ref, or error."""
        sets: list[str] = ["updated_at = NOW()"]
        params: list[Any] = []
        if status is not None:
            sets.append("status = %s")
            params.append(status)
        if plan_json is not None:
            sets.append("plan_json = %s::jsonb")
            params.append(json.dumps(plan_json))
        if checkpoint_ref is not None:
            sets.append("checkpoint_ref = %s")
            params.append(checkpoint_ref)
        if error is not None:
            sets.append("error = %s")
            params.append(error)
        params.append(run_id)
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE llm_agent_runs
                SET {", ".join(sets)}
                WHERE id = %s
                RETURNING id, workspace_id, conversation_id, mode, status, plan_json, checkpoint_ref, error, created_at, updated_at
                """,
                tuple(params),
            )
            row = await cur.fetchone()
            await conn.commit()
        if row is None:
            return None
        return AgentRunRecord(
            id=int(row[0]),
            workspace_id=int(row[1]),
            conversation_id=int(row[2]),
            mode=row[3],
            status=row[4],
            plan_json=row[5] if isinstance(row[5], list) else [],
            checkpoint_ref=str(row[6] or ""),
            error=str(row[7] or ""),
            created_at=row[8],
            updated_at=row[9],
        )

    async def create_agent_approval(
        self,
        *,
        run_id: int,
        tool_name: str,
        args_json: dict[str, Any],
        risk_level: Literal["safe", "caution", "destructive"] = "caution",
    ) -> AgentApprovalRecord:
        """Persist a pending tool approval request."""
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO llm_agent_approvals (run_id, tool_name, args_json, risk_level, status)
                VALUES (%s, %s, %s::jsonb, %s, 'pending')
                RETURNING id, run_id, tool_name, args_json, risk_level, status, scope, pattern, feedback, created_at, resolved_at
                """,
                (run_id, tool_name, json.dumps(args_json), risk_level),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return AgentApprovalRecord(
            id=int(row[0]),
            run_id=int(row[1]),
            tool_name=str(row[2]),
            args_json=row[3] if isinstance(row[3], dict) else {},
            risk_level=row[4],
            status=row[5],
            scope=str(row[6] or "once"),
            pattern=str(row[7] or ""),
            feedback=str(row[8] or ""),
            created_at=row[9],
            resolved_at=row[10],
        )

    async def resolve_agent_approval(
        self,
        approval_id: int,
        *,
        status: Literal["approved", "denied", "feedback", "expired"],
        scope: str = "once",
        pattern: str = "",
        feedback: str = "",
    ) -> AgentApprovalRecord | None:
        """Record a user or timeout resolution on a persisted approval."""
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE llm_agent_approvals
                SET status = %s, scope = %s, pattern = %s, feedback = %s, resolved_at = NOW()
                WHERE id = %s
                RETURNING id, run_id, tool_name, args_json, risk_level, status, scope, pattern, feedback, created_at, resolved_at
                """,
                (status, scope, pattern, feedback, approval_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        if row is None:
            return None
        return AgentApprovalRecord(
            id=int(row[0]),
            run_id=int(row[1]),
            tool_name=str(row[2]),
            args_json=row[3] if isinstance(row[3], dict) else {},
            risk_level=row[4],
            status=row[5],
            scope=str(row[6] or "once"),
            pattern=str(row[7] or ""),
            feedback=str(row[8] or ""),
            created_at=row[9],
            resolved_at=row[10],
        )

    async def prune_old_agent_runs(self, *, retention_days: int = 30) -> int:
        """Delete completed/failed/stopped agent runs older than ``retention_days``."""
        async with self._require_pool().connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM llm_agent_runs
                WHERE status IN ('completed', 'failed', 'stopped')
                  AND updated_at < NOW() - make_interval(days => %s)
                """,
                (max(1, retention_days),),
            )
            deleted = cur.rowcount or 0
            await conn.commit()
        return int(deleted)

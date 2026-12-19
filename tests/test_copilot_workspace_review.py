"""Unit tests for VS Code Copilot-style end-of-turn file edit review (Keep / Undo / Diff)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from llm_proxy.config import Settings
from llm_proxy.db import NodeSelector
from llm_proxy.server import create_app
from llm_proxy.ui.chat_runner import ChatTurnRunner
from llm_proxy.ui.chat_service import ChatStreamManager
from tests.conftest import FakeDatabase, FakePowerManager


@pytest.mark.asyncio
async def test_chat_runner_snapshots_edits_and_emits_copilot_review_at_end(
    tmp_path: Path,
) -> None:
    """File edits are auto-approved during the turn and emit one copilot_review summary at the end."""
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    target = proj_dir / "app.py"
    target.write_text("print('old')\n", encoding="utf-8")

    db = FakeDatabase()
    pm = FakePowerManager(db)
    ws = await db.create_workspace(name="proj", root_path=str(proj_dir))
    conv = await db.create_conversation(
        title="Edit app", model="strata::qwen", workspace_id=ws.id
    )
    msg = await db.add_chat_message(conv.id, role="assistant", content="")

    settings = Settings(_env_file=None, agent_workspace_root=str(tmp_path))
    mgr = ChatStreamManager()
    job, q = mgr.start_job(msg.id, lambda _j: _noop())  # type: ignore[arg-type]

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
        touched: dict[str, dict[str, Any]] = {}
        runner._snapshot_workspace_file_before_edit(
            workspace_root=str(proj_dir),
            rel_path="app.py",
            touched_files=touched,
        )
        # Simulate multiple edits during the turn; second snapshot must preserve original pre-turn content
        target.write_text("print('mid')\n", encoding="utf-8")
        runner._snapshot_workspace_file_before_edit(
            workspace_root=str(proj_dir),
            rel_path="app.py",
            touched_files=touched,
        )
        target.write_text("print('new')\nprint('line2')\n", encoding="utf-8")

        # Also simulate a brand-new file created during the turn
        runner._snapshot_workspace_file_before_edit(
            workspace_root=str(proj_dir),
            rel_path="new_mod.py",
            touched_files=touched,
        )
        (proj_dir / "new_mod.py").write_text("x = 1\n", encoding="utf-8")

        segments: list[dict[str, Any]] = []
        review_seg = runner._finalize_workspace_copilot_review(
            job=job,
            workspace_id=ws.id,
            workspace_root=str(proj_dir),
            assistant_msg_id=msg.id,
            touched_files=touched,
            segments=segments,
        )
        assert review_seg is not None
        assert review_seg["type"] == "copilot_review"
        assert review_seg["status"] == "pending"
        files = review_seg["files"]
        assert len(files) == 2
        app_entry = next(f for f in files if f["path"] == "app.py")
        assert app_entry["existed"] is True
        assert app_entry["original_content"] == "print('old')\n"
        assert app_entry["proposed_content"] == "print('new')\nprint('line2')\n"
        assert app_entry["additions"] >= 2
        assert app_entry["deletions"] >= 1

        new_entry = next(f for f in files if f["path"] == "new_mod.py")
        assert new_entry["existed"] is False
        assert new_entry["additions"] == 1

        # Verify SSE event was published
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        assert any(e and e[0] == "copilot_review" for e in events)


async def _noop() -> None:
    return None


@pytest.mark.asyncio
async def test_workspace_review_keep_and_undo_endpoints(tmp_path: Path) -> None:
    """Keep marks review kept; Undo restores original file content and removes newly created files."""
    proj_dir = tmp_path / "proj-rev"
    proj_dir.mkdir()
    existing_file = proj_dir / "main.py"
    existing_file.write_text("version = 2\n", encoding="utf-8")
    created_file = proj_dir / "extra.py"
    created_file.write_text("temp = True\n", encoding="utf-8")

    db = FakeDatabase()
    settings = Settings(
        _env_file=None, ui_require_auth=False, agent_workspace_root=str(tmp_path)
    )
    app = create_app(
        settings=settings,
        db=db,
        power_manager=FakePowerManager(db),
        mount_ui_app=True,
    )
    ws = await db.create_workspace(name="proj-rev", root_path=str(proj_dir))
    conv = await db.create_conversation(
        title="Review", model="strata::qwen", workspace_id=ws.id
    )
    review_id = "rev123"
    await db.add_chat_message(
        conv.id,
        role="assistant",
        content="Done.",
        segments=[
            {
                "type": "copilot_review",
                "review_id": review_id,
                "workspace_id": ws.id,
                "status": "pending",
                "files": [
                    {
                        "path": "main.py",
                        "existed": True,
                        "original_content": "version = 1\n",
                        "proposed_content": "version = 2\n",
                        "additions": 1,
                        "deletions": 1,
                        "status": "pending",
                    },
                    {
                        "path": "extra.py",
                        "existed": False,
                        "original_content": "",
                        "proposed_content": "temp = True\n",
                        "additions": 1,
                        "deletions": 0,
                        "status": "pending",
                    },
                ],
            }
        ],
    )

    client = TestClient(app)
    csrf = {"Origin": "http://testserver", "X-Requested-With": "fetch"}

    # Keep only main.py
    keep_resp = client.post(
        f"/ui/api/workspaces/{ws.id}/review/{review_id}/keep",
        json={"path": "main.py"},
        headers=csrf,
    )
    assert keep_resp.status_code == 200
    assert existing_file.read_text(encoding="utf-8") == "version = 2\n"

    # Undo remaining (or specific extra.py) removes newly created file
    undo_resp = client.post(
        f"/ui/api/workspaces/{ws.id}/review/{review_id}/undo",
        json={"path": "extra.py"},
        headers=csrf,
    )
    assert undo_resp.status_code == 200
    assert not created_file.exists()

    # Undo main.py explicitly restores original_content
    undo_main = client.post(
        f"/ui/api/workspaces/{ws.id}/review/{review_id}/undo",
        json={"path": "main.py"},
        headers=csrf,
    )
    assert undo_main.status_code == 200
    assert existing_file.read_text(encoding="utf-8") == "version = 1\n"

"""Unit tests for Settings Command Whitelist, IDE checkpoint removal, auto-checkpoints, and chat cleanup."""

from __future__ import annotations

import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from llm_proxy.config import Settings
from llm_proxy.sandbox.git_checkpoints import (
    create_checkpoint,
    delete_checkpoint,
    list_checkpoints,
)
from llm_proxy.server import create_app
from llm_proxy.ui.routes_workspaces import cleanup_conversation_checkpoints
from tests.conftest import FakeDatabase, FakePowerManager


def test_settings_whitelist_section_and_ide_cleanup(tmp_path: Path) -> None:
    """Whitelist is in Settings; Checkpoint & Whitelist tabs/buttons are removed from IDE."""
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
    client = TestClient(app)
    csrf = {"Origin": "http://testserver", "X-Requested-With": "fetch"}

    ws = client.post(
        "/ui/api/workspaces",
        json={"name": "wl-proj", "root_path": "", "trust_preset": "balanced"},
        headers=csrf,
    ).json()
    assert ws["id"] >= 1

    settings_ide = client.get("/ui/partials/settings?section=ide")
    assert settings_ide.status_code == 200
    assert 'id="settings-ide-panel"' in settings_ide.text
    assert 'id="setting-editor-autosave"' in settings_ide.text
    assert 'id="setting-editor-autocomplete"' in settings_ide.text
    assert 'id="settings-whitelist-panel"' in settings_ide.text
    assert 'id="settings-whitelist-workspace"' in settings_ide.text
    assert 'id="settings-whitelist-form"' in settings_ide.text
    assert 'id="settings-whitelist-list"' in settings_ide.text
    assert "wl-proj" in settings_ide.text
    assert "section=whitelist" not in settings_ide.text

    # Add and modify a whitelisted command via POST + PATCH
    add_r = client.post(
        f"/ui/api/workspaces/{ws['id']}/whitelist",
        json={"pattern": "pytest"},
        headers=csrf,
    )
    assert add_r.status_code == 200
    assert add_r.json()["command_whitelist"] == ["pytest"]

    patch_r = client.patch(
        f"/ui/api/workspaces/{ws['id']}/whitelist",
        json={"old_pattern": "pytest", "new_pattern": "pytest -q"},
        headers=csrf,
    )
    assert patch_r.status_code == 200
    assert patch_r.json()["command_whitelist"] == ["pytest -q"]

    settings_general = client.get("/ui/partials/settings?section=general")
    assert settings_general.status_code == 200
    assert 'id="setting-editor-autosave"' not in settings_general.text
    assert 'id="setting-editor-autocomplete"' not in settings_general.text

    ide_panel = client.get("/ui/partials/workspace")
    assert ide_panel.status_code == 200
    assert 'id="workspace-checkpoint-btn"' not in ide_panel.text
    assert 'id="ws-tab-checkpoints"' not in ide_panel.text
    assert 'id="ws-tab-whitelist"' not in ide_panel.text
    assert 'id="workspace-whitelist-pane"' not in ide_panel.text


def test_delete_checkpoint_git_and_snapshot(tmp_path: Path) -> None:
    """delete_checkpoint removes both Git shadow refs and non-git snapshot directories."""
    git_dir = tmp_path / "git_repo"
    git_dir.mkdir()
    subprocess.run(["git", "init"], cwd=git_dir, check=True, capture_output=True)
    (git_dir / "app.py").write_text("print(1)\n", encoding="utf-8")
    cp_git = create_checkpoint(git_dir, label="git-cp")
    assert any(c.ref == cp_git.ref for c in list_checkpoints(git_dir))
    assert delete_checkpoint(git_dir, cp_git.ref) is True
    assert not any(c.ref == cp_git.ref for c in list_checkpoints(git_dir))
    assert delete_checkpoint(git_dir, cp_git.ref) is False

    snap_dir = tmp_path / "plain_dir"
    snap_dir.mkdir()
    (snap_dir / "notes.txt").write_text("hello\n", encoding="utf-8")
    cp_snap = create_checkpoint(snap_dir, label="snap-cp")
    assert any(c.ref == cp_snap.ref for c in list_checkpoints(snap_dir))
    assert delete_checkpoint(snap_dir, cp_snap.ref) is True
    assert not any(c.ref == cp_snap.ref for c in list_checkpoints(snap_dir))
    assert delete_checkpoint(snap_dir, cp_snap.ref) is False


async def test_cleanup_conversation_checkpoints_on_chat_delete(tmp_path: Path) -> None:
    """Deleting a chat removes its checkpoints while preserving other chats' checkpoints."""
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "main.py").write_text("x = 1\n", encoding="utf-8")

    db = FakeDatabase()
    ws = await db.create_workspace(name="ws", root_path=str(ws_dir))
    conv_a = await db.create_conversation(title="Chat A", workspace_id=ws.id)
    conv_b = await db.create_conversation(title="Chat B", workspace_id=ws.id)

    cp_a = create_checkpoint(ws_dir, label="chat-a")
    cp_b = create_checkpoint(ws_dir, label="chat-b")

    await db.add_chat_message(
        conv_a.id,
        role="assistant",
        content="done",
        segments=[{"type": "checkpoint", "ref": cp_a.ref, "workspace_id": ws.id, "label": cp_a.label}],
    )
    await db.add_chat_message(
        conv_b.id,
        role="assistant",
        content="done",
        segments=[{"type": "checkpoint", "ref": cp_b.ref, "workspace_id": ws.id, "label": cp_b.label}],
    )

    removed = await cleanup_conversation_checkpoints(db, conv_a.id)
    assert removed == 1
    remaining_refs = {c.ref for c in list_checkpoints(ws_dir)}
    assert cp_a.ref not in remaining_refs
    assert cp_b.ref in remaining_refs


async def test_chat_turn_body_renders_restore_checkpoint_button(tmp_path: Path) -> None:
    """SSR chat turn template renders Restore Checkpoint button for checkpoint segments."""
    ws_dir = tmp_path / "ws_ssr"
    ws_dir.mkdir()
    db = FakeDatabase()
    ws = await db.create_workspace(name="ws-ssr", root_path=str(ws_dir))
    conv = await db.create_conversation(title="SSR Chat", workspace_id=ws.id)
    await db.add_chat_message(
        conv.id,
        role="assistant",
        content="Updated file.",
        status="done",
        segments=[
            {
                "type": "checkpoint",
                "ref": "snapshot:abc123",
                "workspace_id": ws.id,
                "label": f"chat-{conv.id}-msg-1",
            },
            {"type": "content", "text": "Updated file."},
        ],
    )
    settings = Settings(
        _env_file=None, ui_require_auth=False, agent_workspace_root=str(tmp_path)
    )
    app = create_app(
        settings=settings,
        db=db,
        power_manager=FakePowerManager(db),
        mount_ui_app=True,
    )
    client = TestClient(app)
    resp = client.get(f"/ui/?tab=workspace&workspace_id={ws.id}&conversation_id={conv.id}")
    assert resp.status_code == 200
    assert "copilot-checkpoint-restore-btn" in resp.text
    assert 'data-checkpoint-ref="snapshot:abc123"' in resp.text
    assert f'data-workspace-id="{ws.id}"' in resp.text
    assert "Restore Checkpoint" in resp.text


def test_ungrounded_workspace_action_guard_regex() -> None:
    """_UNGROUNDED_ACTION_RE catches fabricated install/edit claims without matching normal prose."""
    from llm_proxy.ui.chat_runner import (
        _UNGROUNDED_ACTION_RE,
        _WORKSPACE_AGENT_SYSTEM_PROMPT,
    )

    assert "Never claim to have installed a package" in _WORKSPACE_AGENT_SYSTEM_PROMPT
    assert _UNGROUNDED_ACTION_RE.search("Done — **pandas 3.0.5** is now installed:")
    assert _UNGROUNDED_ACTION_RE.search("And `pyproject.toml` now lists:")
    assert _UNGROUNDED_ACTION_RE.search("Successfully installed numpy-2.0")
    assert not _UNGROUNDED_ACTION_RE.search(
        "Here is how pandas DataFrames work in Python."
    )

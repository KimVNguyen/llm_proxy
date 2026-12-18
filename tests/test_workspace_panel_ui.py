"""Unit tests for Step 2: Web IDE workspace panel HTML, file CRUD endpoints, and WS terminal auth."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from llm_proxy.config import Settings
from llm_proxy.server import create_app
from tests.conftest import FakeDatabase, FakePowerManager


def test_workspace_panel_partial_and_file_endpoints(tmp_path: Path) -> None:
    """Step 2: /ui/partials/workspace renders accessible IDE shell and file CRUD works safely."""
    (tmp_path / "hello.py").write_text("print('hello')\n", encoding="utf-8")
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

    # Panel renders cleanly
    panel = client.get("/ui/partials/workspace")
    assert panel.status_code == 200
    assert 'id="workspace-ide-panel"' in panel.text
    assert 'id="workspace-agent-pane"' in panel.text
    assert 'id="chat-form"' in panel.text
    assert 'id="workspace-monaco-host"' in panel.text
    assert 'id="workspace-editor-gutter"' in panel.text
    assert 'aria-label="Workspace Explorer"' in panel.text
    assert 'id="workspace-create-form"' in panel.text

    # Full-page reload with ?tab=workspace renders the Workspace IDE shell and Projects sidebar
    full_page = client.get("/ui/?tab=workspace")
    assert full_page.status_code == 200
    assert 'id="workspace-ide-panel"' in full_page.text
    assert 'data-sidebar-view="workspace"' in full_page.text
    assert 'id="sidebar-projects-section"' in full_page.text

    # Create workspace with auto-created subfolder under agent_workspace_root
    auto_ws = client.post(
        "/ui/api/workspaces",
        json={"name": "auto-app", "root_path": "", "trust_preset": "balanced"},
        headers=csrf,
    )
    assert auto_ws.status_code == 201
    assert (tmp_path / "auto-app").is_dir()

    # Create workspace
    ws = client.post(
        "/ui/api/workspaces",
        json={"name": "ide-repo", "root_path": str(tmp_path), "trust_preset": "balanced"},
        headers=csrf,
    ).json()
    wid = ws["id"]

    # ?new=1 opens the create workspace form even when workspaces already exist
    new_panel = client.get("/ui/partials/workspace?new=1")
    assert new_panel.status_code == 200
    assert 'id="workspace-create-form" class="workspace-create-card" >' in new_panel.text or 'id="workspace-create-form"' in new_panel.text

    # Sidebar and ?workspace_id= selection reflect the created project
    full_with_project = client.get(f"/ui/?tab=workspace&workspace_id={wid}")
    assert full_with_project.status_code == 200
    assert "ide-repo" in full_with_project.text
    assert "sidebar-new-project-item" in full_with_project.text

    # List files
    ls = client.get(f"/ui/api/workspaces/{wid}/files")
    assert ls.status_code == 200
    assert "hello.py" in ls.json()["files"]

    # Read file
    rd = client.get(f"/ui/api/workspaces/{wid}/files/read", params={"path": "hello.py"})
    assert rd.status_code == 200
    assert "print('hello')" in rd.json()["content"]

    # Traversal blocked
    bad = client.get(
        f"/ui/api/workspaces/{wid}/files/read", params={"path": "../../etc/passwd"}
    )
    assert bad.status_code == 400

    # Write file
    wr = client.post(
        f"/ui/api/workspaces/{wid}/files/write",
        json={"path": "notes.md", "content": "# Notes\n"},
        headers=csrf,
    )
    assert wr.status_code == 200
    assert (tmp_path / "notes.md").read_text(encoding="utf-8") == "# Notes\n"

    # WebSocket terminal rejects invalid ticket
    with client.websocket_connect(f"/ui/api/workspaces/{wid}/terminal?ticket=invalid") as ws_conn:
        msg = ws_conn.receive_text()
        assert "unauthorized" in msg.lower()


async def test_workspace_scoped_agent_tools_write_to_project_subdir(
    tmp_path: Path,
) -> None:
    """Embedded agent chat tools scope file operations to the selected project root_path."""
    import httpx

    from llm_proxy.ui.builtin_tools import build_openai_builtin_tools

    proj_dir = tmp_path / "my-proj"
    proj_dir.mkdir()
    db = FakeDatabase()
    settings = Settings(_env_file=None, agent_workspace_root=str(tmp_path))
    async with httpx.AsyncClient() as http_client:
        schemas, handlers = build_openai_builtin_tools(
            ["files"],
            settings=settings,
            db=db,
            http_client=http_client,
            workspace_root=str(proj_dir),
        )
    assert any(s["function"]["name"] == "write_file" for s in schemas)
    res = await handlers["write_file"](
        {"path": "app.py", "content": "print('scoped')\n"}
    )
    assert "app.py" in res
    assert (proj_dir / "app.py").read_text(encoding="utf-8") == "print('scoped')\n"
    assert not (tmp_path / "app.py").exists()


def test_chat_send_with_workspace_id_enables_coding_tools(
    tmp_path: Path, monkeypatch
) -> None:
    """POST /ui/chat/send with workspace_id auto-enables files+terminal tools scoped to project."""
    proj_dir = tmp_path / "proj-x"
    proj_dir.mkdir()
    db = FakeDatabase()
    settings = Settings(
        _env_file=None,
        ui_require_auth=False,
        agent_workspace_root=str(tmp_path),
        agent_allow_terminal=True,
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
        json={"name": "proj-x", "root_path": str(proj_dir), "trust_preset": "balanced"},
        headers=csrf,
    ).json()

    captured: dict[str, object] = {}

    async def _fake_run(self, job, **kwargs):  # type: ignore[no-untyped-def]
        captured.update(kwargs)
        self.chat_manager.publish(job, "done", {"status": "completed"})

    from llm_proxy.ui.chat_runner import ChatTurnRunner

    monkeypatch.setattr(ChatTurnRunner, "run", _fake_run)
    resp = client.post(
        "/ui/chat/send",
        data={
            "message": "list files in project",
            "workspace_id": str(ws["id"]),
        },
        headers=csrf,
    )
    assert resp.status_code == 200
    assert captured.get("workspace_root") == str(proj_dir.resolve())
    tools = captured.get("builtin_tools") or []
    assert "files" in tools
    assert "terminal" in tools


def test_workspace_agent_defaults_to_first_strata_model() -> None:
    """pick_default_strata_model chooses the first Strata model option."""
    from llm_proxy.ui.routes_workspaces import pick_default_strata_model

    opts = [
        {"id": "bosgame::gemma-4", "label": "gemma-4 (bosgame)"},
        {"id": "strata::qwen4-35b-a3b", "label": "qwen4-35b-a3b (strata)"},
        {"id": "strata::qwen4-9b", "label": "qwen4-9b (strata)"},
    ]
    assert pick_default_strata_model(opts) == "strata::qwen4-35b-a3b"
    assert pick_default_strata_model([opts[0]]) == "bosgame::gemma-4"
    assert pick_default_strata_model([]) == ""

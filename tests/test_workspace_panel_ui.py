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


def test_per_project_chat_history_and_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    """Project chats are stored per workspace_id, excluded from standalone Chats, and load in Workspace IDE."""
    dir_a = tmp_path / "proj-a"
    dir_b = tmp_path / "proj-b"
    dir_a.mkdir()
    dir_b.mkdir()
    db = FakeDatabase()
    settings = Settings(
        _env_file=None,
        ui_require_auth=False,
        agent_workspace_root=str(tmp_path),
    )
    app = create_app(
        settings=settings,
        db=db,
        power_manager=FakePowerManager(db),
        mount_ui_app=True,
    )
    client = TestClient(app)
    csrf = {"Origin": "http://testserver", "X-Requested-With": "fetch"}
    ws_a = client.post(
        "/ui/api/workspaces",
        json={"name": "proj-a", "root_path": str(dir_a), "trust_preset": "balanced"},
        headers=csrf,
    ).json()
    ws_b = client.post(
        "/ui/api/workspaces",
        json={"name": "proj-b", "root_path": str(dir_b), "trust_preset": "balanced"},
        headers=csrf,
    ).json()

    from llm_proxy.ui.chat_runner import ChatTurnRunner

    async def _fake_run(self, job, **kwargs):  # type: ignore[no-untyped-def]
        self.chat_manager.publish(job, "done", {"status": "completed"})

    monkeypatch.setattr(ChatTurnRunner, "run", _fake_run)

    import json
    import re

    r_a = client.post(
        "/ui/chat/send",
        data={"message": "Inspect alpha module", "workspace_id": str(ws_a["id"])},
        headers=csrf,
    )
    assert r_a.status_code == 200
    m_a = re.search(r"event:\s*conversation\s*\ndata:\s*(\{[^\n]+\})", r_a.text)
    assert m_a is not None
    conv_a_id = json.loads(m_a.group(1))["id"]

    r_b = client.post(
        "/ui/chat/send",
        data={"message": "Inspect beta module", "workspace_id": str(ws_b["id"])},
        headers=csrf,
    )
    assert r_b.status_code == 200
    m_b = re.search(r"event:\s*conversation\s*\ndata:\s*(\{[^\n]+\})", r_b.text)
    assert m_b is not None
    conv_b_id = json.loads(m_b.group(1))["id"]

    # Standalone Chats tab must not mix in project chats
    standalone_html = client.get("/ui/?tab=chat").text
    assert f"conversation_id={conv_a_id}" not in standalone_html
    assert f"conversation_id={conv_b_id}" not in standalone_html

    # Workspace A loads its own chat history and shows it in Projects sidebar
    ws_a_html = client.get(f"/ui/partials/workspace?workspace_id={ws_a['id']}").text
    assert "Inspect alpha module" in ws_a_html
    assert "Inspect beta module" not in ws_a_html
    assert f'value="{conv_a_id}"' in ws_a_html
    assert f"workspace_id={ws_a['id']}&amp;conversation_id={conv_a_id}" in ws_a_html

    # new_chat=1 opens a fresh blank chat in Workspace A
    new_chat_html = client.get(
        f"/ui/partials/workspace?workspace_id={ws_a['id']}&new_chat=1"
    ).text
    assert 'id="chat_conv_id" name="conversation_id" value=""' in new_chat_html
    assert 'class="chat-user-bubble">Inspect alpha module' not in new_chat_html
    assert 'class="vscode-empty-hint workspace-agent-empty"' in new_chat_html

    # Sidebar partial with active_workspace_id lists project chats for that project
    sb_html = client.get(
        f"/ui/partials/chat/sidebar?active_workspace_id={ws_a['id']}"
    ).text
    assert f"workspace_id={ws_a['id']}&amp;conversation_id={conv_a_id}" in sb_html
    assert f"conversation_id={conv_b_id}" not in sb_html


def test_workspace_command_whitelist_crud_and_approval_flow(
    tmp_path: Path, monkeypatch
) -> None:
    """Command whitelist API validates patterns, and Approve & Whitelist persists and auto-approves."""
    proj_dir = tmp_path / "proj-wl"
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
        json={"name": "proj-wl", "root_path": str(proj_dir), "trust_preset": "balanced"},
        headers=csrf,
    ).json()
    wid = ws["id"]

    # Reject bare wildcard and destructive patterns
    assert (
        client.post(
            f"/ui/api/workspaces/{wid}/whitelist",
            json={"pattern": "*"},
            headers=csrf,
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/ui/api/workspaces/{wid}/whitelist",
            json={"pattern": "rm -rf *"},
            headers=csrf,
        ).status_code
        == 400
    )

    # Add valid command pattern
    add_resp = client.post(
        f"/ui/api/workspaces/{wid}/whitelist",
        json={"pattern": "pytest -q"},
        headers=csrf,
    )
    assert add_resp.status_code == 200
    assert add_resp.json()["command_whitelist"] == ["pytest -q"]

    # List whitelist
    list_resp = client.get(f"/ui/api/workspaces/{wid}/whitelist")
    assert list_resp.status_code == 200
    assert list_resp.json()["command_whitelist"] == ["pytest -q"]

    # Remove command pattern
    del_resp = client.request(
        "DELETE",
        f"/ui/api/workspaces/{wid}/whitelist",
        json={"pattern": "pytest -q"},
        headers=csrf,
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["command_whitelist"] == []

    # Approve & Whitelist from pending approval card persists pattern to workspace
    chat_mgr = app.state.chat_manager
    pending = chat_mgr.create_approval(
        999,
        "run_command",
        {"command": "ruff check src"},
        workspace_id=wid,
    )
    appr_resp = client.post(
        f"/ui/chat/tool-approval/{pending.approval_id}",
        data={"decision": "approve", "whitelist": "1"},
        headers=csrf,
    )
    assert appr_resp.status_code == 200
    assert appr_resp.json()["whitelisted_pattern"] == "ruff check src"
    assert (
        client.get(f"/ui/api/workspaces/{wid}/whitelist").json()["command_whitelist"]
        == ["ruff check src"]
    )


def test_workspace_chats_new_and_delete_partials(tmp_path: Path) -> None:
    """Workspace chats can be created and deleted just like notebook chats."""
    proj_dir = tmp_path / "proj-chats"
    proj_dir.mkdir()
    db = FakeDatabase()
    settings = Settings(
        _env_file=None,
        ui_require_auth=False,
        agent_workspace_root=str(tmp_path),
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
        json={"name": "proj-chats", "root_path": str(proj_dir), "trust_preset": "balanced"},
        headers=csrf,
    ).json()
    wid = ws["id"]

    new_resp = client.post(f"/ui/partials/workspace/{wid}/chats/new", headers=csrf)
    assert new_resp.status_code == 200
    assert 'id="sidebar-project-chats-menu"' in new_resp.text
    convs = [c for c in db.conversations.values() if c.workspace_id == wid]
    assert len(convs) == 1
    cid = convs[0].id
    assert f'value="{cid}"' in new_resp.text
    assert f"/ui/partials/workspace/{wid}/chats/{cid}/delete" in new_resp.text

    del_resp = client.post(
        f"/ui/partials/workspace/{wid}/chats/{cid}/delete", headers=csrf
    )
    assert del_resp.status_code == 200
    assert cid not in db.conversations




def test_command_always_allow_session_and_prefix_whitelist() -> None:
    """Always Allow works for non-workspace chats via session rules and supports prefix patterns."""
    db = FakeDatabase()
    settings = Settings(_env_file=None, ui_require_auth=False)
    app = create_app(
        settings=settings,
        db=db,
        power_manager=FakePowerManager(db),
        mount_ui_app=True,
    )
    client = TestClient(app)
    csrf = {"Origin": "http://testserver", "X-Requested-With": "fetch"}

    chat_mgr = app.state.chat_manager
    pending = chat_mgr.create_approval(
        777,
        "run_command",
        {"command": "pytest -q tests/test_ui.py"},
        workspace_id=None,
        conversation_id=42,
    )
    resp = client.post(
        f"/ui/chat/tool-approval/{pending.approval_id}",
        data={
            "decision": "approve",
            "always_allow": "1",
            "whitelist_pattern": "pytest",
        },
        headers=csrf,
    )
    assert resp.status_code == 200
    assert resp.json()["approved"] is True
    assert resp.json()["whitelisted_pattern"] == "pytest"
    assert chat_mgr.get_always_allow_commands(42) == ["pytest"]

    # Multiple base command patterns (e.g. from &&-chained command) can be allowed together
    pending_chain = chat_mgr.create_approval(
        778,
        "run_command",
        {"command": "uv add pandas && echo '--- pyproject.toml ---' && cat pyproject.toml"},
        workspace_id=None,
        conversation_id=43,
    )
    resp_chain = client.post(
        f"/ui/chat/tool-approval/{pending_chain.approval_id}",
        data={
            "decision": "approve",
            "always_allow": "1",
            "whitelist_patterns": '["uv add *", "echo *", "cat *"]',
        },
        headers=csrf,
    )
    assert resp_chain.status_code == 200
    assert resp_chain.json()["approved"] is True
    assert resp_chain.json()["whitelisted_patterns"] == ["uv add *", "echo *", "cat *"]
    assert chat_mgr.get_always_allow_commands(43) == ["uv add *", "echo *", "cat *"]


def test_workspace_terminal_drawer_toggle_controls_rendered(tmp_path: Path) -> None:
    """Workspace IDE renders show/hide controls for the bottom terminal drawer."""
    proj_dir = tmp_path / "proj-term"
    proj_dir.mkdir()
    db = FakeDatabase()
    settings = Settings(
        _env_file=None,
        ui_require_auth=False,
        agent_workspace_root=str(tmp_path),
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
        json={"name": "proj-term", "root_path": str(proj_dir), "trust_preset": "balanced"},
        headers=csrf,
    ).json()
    resp = client.get(f"/ui/partials/workspace?workspace_id={ws['id']}")
    assert resp.status_code == 200
    assert 'id="workspace-drawer"' in resp.text
    assert 'id="workspace-drawer-toggle-btn"' in resp.text
    assert 'id="workspace-drawer-hide-btn"' in resp.text
    assert 'id="workspace-diagnostics-btn"' not in resp.text
    assert 'id="workspace-resizer-explorer"' in resp.text
    assert 'id="workspace-resizer-drawer"' in resp.text
    assert 'id="workspace-resizer-agent"' in resp.text


def test_workspace_terminal_ws_ticket_and_pty_roundtrip(tmp_path: Path) -> None:
    """Valid ws-ticket connects to workspace PTY and echoes command output."""
    proj_dir = tmp_path / "proj-pty"
    proj_dir.mkdir()
    db = FakeDatabase()
    settings = Settings(
        _env_file=None,
        ui_require_auth=False,
        agent_workspace_root=str(tmp_path),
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
        json={"name": "proj-pty", "root_path": str(proj_dir), "trust_preset": "balanced"},
        headers=csrf,
    ).json()
    wid = ws["id"]
    ticket_resp = client.post(f"/ui/api/workspaces/{wid}/ws-ticket", headers=csrf)
    assert ticket_resp.status_code == 200
    ticket = ticket_resp.json()["ticket"]

    with client.websocket_connect(f"/ui/api/workspaces/{wid}/terminal?ticket={ticket}") as ws_conn:
        ws_conn.send_text("echo hello_pty\n")
        collected = ""
        for _ in range(15):
            collected += ws_conn.receive_text()
            if "hello_pty" in collected:
                break
        assert "hello_pty" in collected

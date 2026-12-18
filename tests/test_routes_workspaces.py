"""Unit tests for Epic 5: Workspaces API, WS single-use tickets, checkpoints, and CSP ws: header."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from llm_proxy.config import Settings
from llm_proxy.middleware import CONTENT_SECURITY_POLICY
from llm_proxy.server import create_app
from llm_proxy.ui.routes_workspaces import WsTicketStore
from tests.conftest import FakeDatabase, FakePowerManager


def test_csp_allows_websocket_connect_without_weakening_script_src() -> None:
    """S5.1: CSP permits ws:/wss: in connect-src while keeping strict script-src 'self'."""
    assert "script-src 'self'" in CONTENT_SECURITY_POLICY
    assert "connect-src 'self' ws: wss:" in CONTENT_SECURITY_POLICY


def test_ws_ticket_store_single_use_and_expiry() -> None:
    """S5.3: WsTicketStore issues single-use tickets that cannot be replayed or expired."""
    now = 1000.0
    store = WsTicketStore(ttl_seconds=30.0, clock=lambda: now)
    ticket = store.issue(workspace_id=7, actor="alice")
    assert store.consume(ticket, workspace_id=7) == "alice"
    # Second consume must fail (single-use)
    assert store.consume(ticket, workspace_id=7) is None

    ticket2 = store.issue(workspace_id=7, actor="bob")
    assert store.consume(ticket2, workspace_id=8) is None  # wrong workspace
    now += 40.0
    assert store.consume(ticket2, workspace_id=7) is None  # expired


def test_workspaces_routes_crud_and_ws_ticket(tmp_path: Path) -> None:
    """S5.3: Workspaces endpoints create, list, update trust preset, link notebook, and issue WS ticket."""
    db = FakeDatabase()
    settings = Settings(_env_file=None, ui_require_auth=False, agent_workspace_root=str(tmp_path))
    app = create_app(
        settings=settings,
        db=db,
        power_manager=FakePowerManager(db),
        mount_ui_app=True,
    )
    client = TestClient(app)
    csrf_headers = {"Origin": "http://testserver", "X-Requested-With": "fetch"}

    # Missing Origin on mutating route is rejected by CSRF guard (403)
    resp_no_csrf = client.post(
        "/ui/api/workspaces",
        json={"name": "blocked", "root_path": str(tmp_path)},
    )
    assert resp_no_csrf.status_code == 403

    # Create workspace
    resp = client.post(
        "/ui/api/workspaces",
        json={"name": "demo-repo", "root_path": str(tmp_path), "trust_preset": "balanced"},
        headers=csrf_headers,
    )
    assert resp.status_code == 201
    ws = resp.json()
    wid = ws["id"]
    assert ws["name"] == "demo-repo"

    # List workspaces
    resp_list = client.get("/ui/api/workspaces")
    assert resp_list.status_code == 200
    assert any(item["id"] == wid for item in resp_list.json()["workspaces"])

    # Update trust preset & linked notebook
    resp_upd = client.patch(
        f"/ui/api/workspaces/{wid}",
        json={"trust_preset": "strict", "linked_notebook_id": 5},
        headers=csrf_headers,
    )
    assert resp_upd.status_code == 200
    assert resp_upd.json()["trust_preset"] == "strict"
    assert resp_upd.json()["linked_notebook_id"] == 5

    # Mint WS ticket
    resp_ticket = client.post(
        f"/ui/api/workspaces/{wid}/ws-ticket", headers=csrf_headers
    )
    assert resp_ticket.status_code == 200
    assert len(resp_ticket.json()["ticket"]) >= 24

    # Diagnostics endpoint
    (tmp_path / "sample.py").write_text("import sys\n", encoding="utf-8")
    resp_diag = client.get(f"/ui/api/workspaces/{wid}/diagnostics")
    assert resp_diag.status_code == 200
    assert isinstance(resp_diag.json()["diagnostics"], list)

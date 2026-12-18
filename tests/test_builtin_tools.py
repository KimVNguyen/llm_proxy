"""Unit tests for workspace-jailed file, patch, terminal, web, and notebook Harness tools."""

import asyncio
import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest
import respx

from llm_proxy.config import Settings
from llm_proxy.models import (
    InstanceUpsertRequest,
    NotebookNoteCreateRequest,
    NotebookSourceCreateRequest,
    NotebookUpsertRequest,
)
from llm_proxy.server import create_app
from llm_proxy.ui.builtin_tools import (
    build_openai_builtin_tools,
    clear_web_search_cache,
    fetch_url,
    grep_search,
    list_files,
    list_notebook_notes_tool,
    list_notebook_sources_tool,
    parse_optional_bool,
    patch_file,
    patch_notebook_source_tool,
    prevalidate_notebook_source_patch,
    preview_file_patch,
    preview_file_write,
    preview_notebook_source_patch,
    read_file,
    read_notebook_note_tool,
    read_notebook_source_tool,
    resolve_workspace_path,
    run_terminal_command,
    save_notebook_note_tool,
    save_notebook_source_tool,
    search_notebook_tool,
    web_search,
    write_file,
)
from llm_proxy.ui.mcp_tools import execute_tool_calls
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager


def test_resolve_workspace_path_blocks_traversal_symlinks_and_secrets(
    tmp_path: Path,
) -> None:
    """Path resolver enforces workspace jail, blocks symlinks outside root, and protects secrets."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=123\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("outside", encoding="utf-8")
    escape_link = ws / "escape.txt"
    escape_link.symlink_to(outside)

    resolved = resolve_workspace_path(str(ws), "app.py")
    assert resolved == (ws / "app.py").resolve()

    with pytest.raises(ValueError, match="outside workspace"):
        resolve_workspace_path(str(ws), "../secret.txt")
    with pytest.raises(ValueError, match="outside workspace"):
        resolve_workspace_path(str(ws), "escape.txt")
    with pytest.raises(ValueError, match="protected"):
        resolve_workspace_path(str(ws), ".env")
    with pytest.raises(ValueError, match="protected"):
        resolve_workspace_path(str(ws), "certs/server.key")


def test_file_list_grep_read_patch_and_write(tmp_path: Path) -> None:
    """File tools list, search, read bounded lines, write, and patch uniquely."""
    ws = tmp_path / "ws"
    ws.mkdir()
    write_file(str(ws), "src/demo.py", "def greet():\n    return 'hello'\n")

    listed = list_files(str(ws), ".")
    assert "src/demo.py" in listed

    grep_out = grep_search(str(ws), "hello", ".")
    assert "src/demo.py:2:" in grep_out

    read_out = read_file(str(ws), "src/demo.py", start_line=1, end_line=2)
    assert "1: def greet():" in read_out
    assert "2:     return 'hello'" in read_out

    patched = patch_file(str(ws), "src/demo.py", "return 'hello'", "return 'world'")
    assert "Patched" in patched
    assert "return 'world'" in (ws / "src/demo.py").read_text(encoding="utf-8")

    # Expected failure: missing old_text
    with pytest.raises(ValueError, match="not found"):
        patch_file(str(ws), "src/demo.py", "nonexistent", "x")

    # Expected failure: ambiguous old_text
    write_file(str(ws), "src/dup.txt", "item\nitem\n")
    with pytest.raises(ValueError, match="multiple times"):
        patch_file(str(ws), "src/dup.txt", "item", "updated")


async def test_run_terminal_command_scrubs_env_and_enforces_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Terminal execution scrubs sensitive env vars and kills timed-out commands."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("LLM_PROXY_API_KEY", "super-secret-value")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db")

    out = await run_terminal_command(
        str(ws),
        "python3 -c \"import os; print(os.environ.get('LLM_PROXY_API_KEY', 'CLEAN'), os.environ.get('DATABASE_URL', 'CLEAN'))\"",
        timeout_seconds=5.0,
    )
    assert "exit_code=0" in out
    assert "CLEAN CLEAN" in out
    assert "super-secret-value" not in out

    # Expected failure: timeout enforcement
    with pytest.raises(TimeoutError):
        await run_terminal_command(str(ws), "sleep 5", timeout_seconds=0.1)
    assert os.environ.get("LLM_PROXY_API_KEY") == "super-secret-value"


@respx.mock
async def test_web_search_providers_and_ssrf_safe_fetch_url(
    test_settings: Settings,
) -> None:
    """web_search supports SearXNG/DuckDuckGo and fetch_url strips HTML while blocking private IPs."""
    respx.get("http://192.168.1.60:8080/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "FastAPI Docs",
                        "url": "https://fastapi.tiangolo.com/",
                        "content": "Modern Python web framework.",
                    }
                ]
            },
        )
    )
    searx_settings = test_settings.model_copy(
        update={
            "web_search_provider": "searxng",
            "web_search_url": "http://192.168.1.60:8080",
        }
    )
    async with httpx.AsyncClient() as client:
        searx_out = await web_search(
            "FastAPI",
            settings=searx_settings,
            http_client=client,
        )
    assert "FastAPI Docs" in searx_out
    assert "https://fastapi.tiangolo.com/" in searx_out

    respx.get("https://html.duckduckgo.com/html/").mock(
        return_value=httpx.Response(
            200,
            text='<a class="result__a" href="https://example.com/pg">PostgreSQL Guide</a>'
            '<a class="result__snippet">Vector search guide</a>',
        )
    )
    ddg_settings = test_settings.model_copy(
        update={"web_search_provider": "duckduckgo"}
    )
    async with httpx.AsyncClient() as client:
        ddg_out = await web_search(
            "pgvector", settings=ddg_settings, http_client=client
        )
    assert "PostgreSQL Guide" in ddg_out

    respx.get("https://example.com/article").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><head><script>alert(1)</script></head><body><h1>Hello</h1><p>Clean body.</p></body></html>",
        )
    )
    async with httpx.AsyncClient() as client:
        page_txt = await fetch_url("https://example.com/article", http_client=client)
    assert "Hello" in page_txt
    assert "Clean body." in page_txt
    assert "alert(1)" not in page_txt

    # Expected failure: private/loopback/metadata IPs blocked by SSRF guard
    async with httpx.AsyncClient() as client:
        for bad_url in (
            "http://127.0.0.1:8004/healthz",
            "http://192.168.1.150:8000/v1/models",
            "http://169.254.169.254/latest/meta-data/",
        ):
            with pytest.raises(ValueError, match="not allowed|disabled|private|public"):
                await fetch_url(bad_url, http_client=client)


async def test_active_notebook_tools_search_and_save_note(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """Notebook tools let the LLM search sources and pin notes into Notes & Studio."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Agent Notes"))
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Power Spec",
            content="Wake-on-LAN sends magic packets to UDP port 9.",
            source_type="markdown",
        ),
    )
    async with httpx.AsyncClient() as client:
        search_out = await search_notebook_tool(
            fake_db,
            nb.id,
            "magic packets",
            settings=test_settings,
            http_client=client,
        )
    assert "Power Spec" in search_out
    assert "UDP port 9" in search_out

    note_out = await save_notebook_note_tool(
        fake_db,
        nb.id,
        "WoL Port",
        "Nodes wake via UDP port 9.",
    )
    assert "Saved note" in note_out
    notes = await fake_db.list_notebook_notes(nb.id)
    assert len(notes) == 1
    assert notes[0].title == "WoL Port"


@respx.mock
async def test_chat_runner_executes_builtin_file_patch_and_terminal_tools(
    tmp_path: Path,
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """ChatTurnRunner executes patch_file + run_command, audits mutations, and streams final reply."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.py").write_text("VALUE = 1\n", encoding="utf-8")

    await fake_db.upsert_instance(
        "tool-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    call_count = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        payload = json.loads(request.content.decode("utf-8"))
        tool_names = {t["function"]["name"] for t in payload.get("tools", [])}
        assert {"patch_file", "run_command", "read_file"}.issubset(tool_names)
        if call_count == 1:
            tc = {
                "index": 0,
                "id": "call_patch",
                "type": "function",
                "function": {
                    "name": "patch_file",
                    "arguments": json.dumps(
                        {
                            "path": "hello.py",
                            "old_text": "VALUE = 1",
                            "new_text": "VALUE = 2",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        if call_count == 2:
            tc = {
                "index": 0,
                "id": "call_cmd",
                "type": "function",
                "function": {
                    "name": "run_command",
                    "arguments": json.dumps(
                        {"command": 'python3 -c "import hello; print(hello.VALUE)"'}
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Updated VALUE to 2 and verified."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    tool_settings = test_settings.model_copy(
        update={
            "agent_workspace_root": str(ws),
            "agent_allow_terminal": True,
            "agent_require_tool_approval": False,
        }
    )
    app = create_app(
        settings=tool_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream

        chat_page = await client.get("/ui/?tab=chat")
        assert chat_page.status_code == 200
        assert 'name="builtin_tools" value="files"' in chat_page.text
        assert 'name="builtin_tools" value="terminal"' in chat_page.text
        assert 'name="builtin_tools" value="web"' in chat_page.text

        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Update hello.py VALUE to 2 and test it",
                "builtin_tools": ["files", "terminal"],
            },
        )
        assert resp.status_code == 200
        assert "event: tool_call" in resp.text
        assert "event: tool_result" in resp.text
        assert "Updated VALUE to 2 and verified." in resp.text

    assert (ws / "hello.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    events = await fake_db.list_audit_events(limit=20)
    actions = {e.action for e in events}
    assert "tool.patch_file" in actions
    assert "tool.run_command" in actions


@respx.mock
async def test_brave_web_search_caches_results_within_ttl(
    test_settings: Settings,
) -> None:
    """Brave Search responses are cached in memory for repeated queries within TTL."""
    clear_web_search_cache()
    brave_route = respx.get("https://api.search.brave.com/res/v1/web/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "web": {
                    "results": [
                        {
                            "title": "pgvector GitHub",
                            "url": "https://github.com/pgvector/pgvector",
                            "description": "Open-source vector similarity search for Postgres.",
                        }
                    ]
                }
            },
        )
    )
    brave_settings = test_settings.model_copy(
        update={
            "web_search_provider": "brave",
            "web_search_api_key": "brave-test-key",
            "web_search_cache_ttl_seconds": 300,
        }
    )
    async with httpx.AsyncClient() as client:
        first = await web_search(
            "pgvector hnsw", settings=brave_settings, http_client=client
        )
        second = await web_search(
            "  pgvector   hnsw ", settings=brave_settings, http_client=client
        )
    assert first == second
    assert "pgvector GitHub" in first
    assert brave_route.call_count == 1


@respx.mock
async def test_chat_runner_tool_approval_approve_and_deny_flow(
    tmp_path: Path,
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Mutating and terminal tools pause for UI Approve/Deny before executing."""
    import asyncio

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.py").write_text("VALUE = 1\n", encoding="utf-8")
    await fake_db.upsert_instance(
        "approve-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    call_count = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            tc = {
                "index": 0,
                "id": "call_patch",
                "type": "function",
                "function": {
                    "name": "patch_file",
                    "arguments": json.dumps(
                        {
                            "path": "hello.py",
                            "old_text": "VALUE = 1",
                            "new_text": "VALUE = 2",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        if call_count == 2:
            tc = {
                "index": 0,
                "id": "call_cmd",
                "type": "function",
                "function": {
                    "name": "run_command",
                    "arguments": json.dumps({"command": "touch should_not_exist.txt"}),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Patched file; command denied."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    tool_settings = test_settings.model_copy(
        update={
            "agent_workspace_root": str(ws),
            "agent_allow_terminal": True,
            "agent_require_tool_approval": True,
        }
    )
    app = create_app(
        settings=tool_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream

        async def _approve_loop() -> None:
            seen: set[str] = set()
            for _ in range(100):
                approvals = getattr(app.state.chat_manager, "_approvals", {})
                for aid, item in list(approvals.items()):
                    if aid not in seen and not item.event.is_set():
                        seen.add(aid)
                        decision = (
                            "approve" if item.tool_name == "patch_file" else "deny"
                        )
                        r = await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": decision},
                        )
                        assert r.status_code == 200
                if len(seen) >= 2:
                    return
                await asyncio.sleep(0.02)

        approver = asyncio.create_task(_approve_loop())
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Patch and run",
                "builtin_tools": ["files", "terminal"],
            },
        )
        await approver
        assert resp.status_code == 200
        assert "event: tool_approval" in resp.text
        assert "Patched file; command denied." in resp.text

    assert (ws / "hello.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert not (ws / "should_not_exist.txt").exists()
    events = await fake_db.list_audit_events(limit=20)
    actions = {e.action for e in events}
    assert "tool.patch_file" in actions
    assert "tool.run_command" not in actions


@respx.mock
async def test_notebook_source_read_and_gated_patch_with_diff_preview(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Notebook chats expose source list/read/patch tools with unified diff approval gating."""
    import asyncio

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Editable Lore"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Chapter 1",
            content="Alpha line.\nBeta line.\nGamma line.",
            source_type="markdown",
        ),
    )

    listed = await list_notebook_sources_tool(fake_db, nb.id)
    assert f"#{src.id}" in listed
    assert "Chapter 1" in listed
    read_out = await read_notebook_source_tool(fake_db, nb.id, src.id)
    assert "Beta line." in read_out

    with pytest.raises(ValueError, match="not found"):
        await patch_notebook_source_tool(
            fake_db, nb.id, src.id, old_text="Missing line", new_text="X"
        )

    await fake_db.upsert_instance(
        "nb-patch-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    call_count = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            tc = {
                "index": 0,
                "id": "call_nb_patch_1",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "old_text": "Beta line.",
                            "new_text": "Beta updated.",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        if call_count == 2:
            tc = {
                "index": 0,
                "id": "call_nb_patch_2",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "old_text": "Gamma line.",
                            "new_text": "Gamma denied.",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"First patch applied; second denied."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream

        async def _approve_loop() -> None:
            seen: list[str] = []
            for _ in range(100):
                approvals = getattr(app.state.chat_manager, "_approvals", {})
                for aid, item in list(approvals.items()):
                    if aid not in seen and not item.event.is_set():
                        seen.append(aid)
                        decision = "approve" if len(seen) == 1 else "deny"
                        r = await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": decision},
                        )
                        assert r.status_code == 200
                if len(seen) >= 2:
                    return
                await asyncio.sleep(0.02)

        approver = asyncio.create_task(_approve_loop())
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Update Chapter 1",
                "notebook_id": str(nb.id),
            },
        )
        await approver
        assert resp.status_code == 200
        assert "event: tool_approval" in resp.text
        assert "-Beta line." in resp.text
        assert "+Beta updated." in resp.text
        assert "First patch applied; second denied." in resp.text

    updated = await fake_db.get_notebook_source(nb.id, src.id)
    assert updated is not None
    assert "Beta updated." in updated.content
    assert "Gamma denied." not in updated.content
    events = await fake_db.list_audit_events(limit=20)
    assert any(e.action == "tool.patch_notebook_source" for e in events)


async def test_save_notebook_source_tool_saves_to_sources_and_not_notes(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """save_notebook_source_tool persists to Notebook sources (not notes) and exposes schema."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Sources Tool NB"))
    out = await save_notebook_source_tool(
        fake_db,
        nb.id,
        "Saved Spec",
        "# Spec\nDetails saved as a source.",
        source_type="markdown",
    )
    assert "Saved source #" in out
    assert "Saved Spec" in out

    sources = await fake_db.list_notebook_sources(nb.id)
    notes = await fake_db.list_notebook_notes(nb.id)
    assert len(sources) == 1
    assert sources[0].title == "Saved Spec"
    assert sources[0].source_type == "markdown"
    assert "Details saved as a source." in sources[0].content
    assert notes == []

    async with httpx.AsyncClient() as client:
        schemas, handlers = build_openai_builtin_tools(
            settings=test_settings,
            db=fake_db,
            http_client=client,
            enabled_groups=[],
            notebook_id=nb.id,
            actor="tester",
        )
        names = {s["function"]["name"] for s in schemas}
        assert "save_notebook_source" in names
        assert "save_notebook_note" in names
        via_handler = await handlers["save_notebook_source"](
            {
                "title": "Second Source",
                "content": "More source content",
                "source_type": "text",
            }
        )
        assert "Saved source #" in via_handler
    assert len(await fake_db.list_notebook_sources(nb.id)) == 2
    assert await fake_db.list_notebook_notes(nb.id) == []
    events = await fake_db.list_audit_events(limit=10)
    assert any(e.action == "tool.save_notebook_source" for e in events)


async def test_preview_notebook_source_patch_includes_proposed_changes_when_source_missing(
    fake_db: FakeDatabase,
) -> None:
    """Approval preview still shows proposed title/old/new text when source_id is not found."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Missing Source NB"))
    preview = await preview_notebook_source_patch(
        fake_db,
        nb.id,
        2,
        old_text="Original line 1\nOriginal line 2",
        new_text="Added item A\nAdded item B",
        new_title="Updated Spec",
    )
    assert "Source #2 (not found)" in preview
    assert "Updated Spec" in preview
    assert "-Original line 1" in preview
    assert "-Original line 2" in preview
    assert "+Added item A" in preview
    assert "+Added item B" in preview

    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Existing Doc",
            content="Some content",
            source_type="markdown",
        ),
    )
    fallback = await preview_notebook_source_patch(
        fake_db,
        nb.id,
        src.id,
        old_text="Nonexistent anchor",
        new_text="New line 1\nNew line 2",
    )
    assert f"Source #{src.id}: Existing Doc" in fallback
    assert "-Nonexistent anchor" in fallback
    assert "+New line 1" in fallback
    assert "+New line 2" in fallback


@respx.mock
async def test_chat_runner_approval_gate_shows_proposed_item_for_missing_notebook_source(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """tool_approval SSE event includes proposed addition even when target source #2 is missing."""
    import asyncio

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Gate Preview NB"))
    await fake_db.upsert_instance(
        "nb-missing-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.151:8000",
        ),
    )

    call_count = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            tc = {
                "index": 0,
                "id": "call_nb_missing",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": 2,
                            "old_text": "Existing section",
                            "new_text": "Existing section\n- New item to add",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Denied missing source patch."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.151:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream

        async def _deny_first() -> None:
            for _ in range(100):
                approvals = getattr(app.state.chat_manager, "_approvals", {})
                for aid, item in list(approvals.items()):
                    if not item.event.is_set():
                        r = await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "deny"},
                        )
                        assert r.status_code == 200
                        return
                await asyncio.sleep(0.02)

        denier = asyncio.create_task(_deny_first())
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Add new item to source 2",
                "notebook_id": str(nb.id),
            },
        )
        await denier
        assert resp.status_code == 200
        assert "event: tool_approval" in resp.text
        assert "Source #2 (not found)" in resp.text
        assert "+- New item to add" in resp.text
        assert "Denied missing source patch." in resp.text


@respx.mock
async def test_chat_runner_emits_running_tool_status_indicator(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """ChatTurnRunner emits status='Running tool: ...' SSE events during tool execution."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Tool Status NB"))
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Notes",
            content="Alpha beacon details.",
            source_type="markdown",
        ),
    )
    await fake_db.upsert_instance(
        "tool-status-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.152:8000",
        ),
    )

    call_count = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            tc = {
                "index": 0,
                "id": "call_list_1",
                "type": "function",
                "function": {
                    "name": "list_notebook_sources",
                    "arguments": "{}",
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Listed sources."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.152:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "What sources exist?",
                "notebook_id": str(nb.id),
            },
        )
        assert resp.status_code == 200
        assert "event: tool_call" in resp.text
        assert (
            '"text": "Running tool: list_notebook_sources\\u2026"' in resp.text
            or '"text": "Running tool: list_notebook_sources…"' in resp.text
        )
        assert '"state": "tool"' in resp.text
        assert "event: tool_result" in resp.text
        assert "Listed sources." in resp.text


async def test_notebook_note_recall_tools_list_filter_and_read(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """Notebook chats expose list_notebook_notes and read_notebook_note for recalling saved notes."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Recall Notes NB"))
    assert (
        await list_notebook_notes_tool(fake_db, nb.id) == "(no notes in this notebook)"
    )

    note_a = await fake_db.add_notebook_note(
        nb.id,
        NotebookNoteCreateRequest(
            title="Architecture Decisions",
            content="Line 1: Use pgvector.\nLine 2: Keep notes unindexed.",
            note_type="note",
        ),
    )
    await fake_db.add_notebook_note(
        nb.id,
        NotebookNoteCreateRequest(
            title="Weekly Summary",
            content="All GPU nodes healthy.",
            note_type="summary",
        ),
    )

    all_notes = await list_notebook_notes_tool(fake_db, nb.id)
    assert f"#{note_a.id}: Architecture Decisions [note]" in all_notes
    assert "Weekly Summary [summary]" in all_notes

    filtered = await list_notebook_notes_tool(fake_db, nb.id, query="pgvector")
    assert "Architecture Decisions" in filtered
    assert "Weekly Summary" not in filtered

    read_out = await read_notebook_note_tool(
        fake_db, nb.id, note_a.id, start_line=1, end_line=2
    )
    assert f"# Architecture Decisions (note #{note_a.id}, lines 1-2 of 2)" in read_out
    assert "1: Line 1: Use pgvector." in read_out
    assert "2: Line 2: Keep notes unindexed." in read_out

    with pytest.raises(ValueError, match="not found"):
        await read_notebook_note_tool(fake_db, nb.id, 99999)

    async with httpx.AsyncClient() as client:
        schemas, handlers = build_openai_builtin_tools(
            settings=test_settings,
            db=fake_db,
            http_client=client,
            enabled_groups=[],
            notebook_id=nb.id,
            actor="tester",
        )
        names = {s["function"]["name"] for s in schemas}
        assert {"list_notebook_notes", "read_notebook_note"}.issubset(names)
        listed = await handlers["list_notebook_notes"]({"query": "GPU"})
        assert "Weekly Summary" in listed
        read_via_handler = await handlers["read_notebook_note"]({"note_id": note_a.id})
        assert "Use pgvector" in read_via_handler


async def test_notebook_source_not_found_errors_and_preview_list_available_ids(
    fake_db: FakeDatabase,
) -> None:
    """Missing source errors and approval preview include existing notebook source IDs and titles."""
    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Available Sources NB")
    )
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Lorebook",
            content="Lore body.",
            source_type="markdown",
        ),
    )

    with pytest.raises(ValueError) as read_exc:
        await read_notebook_source_tool(fake_db, nb.id, 999)
    assert "Notebook source #999 not found" in str(read_exc.value)
    assert f"#{src.id} 'Lorebook'" in str(read_exc.value)

    with pytest.raises(ValueError) as patch_exc:
        await patch_notebook_source_tool(
            fake_db, nb.id, 999, old_text="a", new_text="b"
        )
    assert "Notebook source #999 not found" in str(patch_exc.value)
    assert f"#{src.id} 'Lorebook'" in str(patch_exc.value)

    preview = await preview_notebook_source_patch(
        fake_db, nb.id, 999, old_text="a", new_text="b"
    )
    assert "Source #999 (not found)" in preview
    assert f"#{src.id} 'Lorebook'" in preview
    assert "-a" in preview
    assert "+b" in preview


@respx.mock
async def test_notebook_source_tool_crud_discovers_non_one_source_id_from_prompt(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Mock LLM discovers non-1 source_id purely from injected prompt context and patches it cleanly."""
    import asyncio

    nb_deleted = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Deleted Earlier NB")
    )
    await fake_db.delete_notebook(nb_deleted.id)
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Non-One IDs NB"))

    deleted_src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Old Source", content="old", source_type="markdown"
        ),
    )
    await fake_db.delete_notebook_source(nb.id, deleted_src.id)

    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Lorebook",
            content="Line A.\nOriginal rule.\nLine C.",
            source_type="markdown",
        ),
    )
    assert src.id != 1

    # Verify save/list/read tools for both sources and notes with non-1 IDs
    saved_src_msg = await save_notebook_source_tool(
        fake_db, nb.id, "Extra Source", "Extra content.", source_type="text"
    )
    assert "Saved source #" in saved_src_msg
    assert "Extra Source" in await list_notebook_sources_tool(fake_db, nb.id)
    assert "Original rule." in await read_notebook_source_tool(fake_db, nb.id, src.id)

    deleted_note = await fake_db.add_notebook_note(
        nb.id, NotebookNoteCreateRequest(title="Old Note", content="x")
    )
    await fake_db.delete_notebook_note(nb.id, deleted_note.id)
    saved_note_msg = await save_notebook_note_tool(
        fake_db, nb.id, "Non-One Note", "Note line 1.\nNote line 2."
    )
    assert "Saved note #" in saved_note_msg
    notes = await fake_db.list_notebook_notes(nb.id)
    assert len(notes) == 1 and notes[0].id != 1
    assert "Non-One Note" in await list_notebook_notes_tool(fake_db, nb.id)
    assert "Note line 2." in await read_notebook_note_tool(fake_db, nb.id, notes[0].id)

    await fake_db.upsert_instance(
        "nb-nonone-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.153:8000",
        ),
    )

    call_count = 0
    discovered_ids: list[int] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        req_payload = json.loads(request.content.decode("utf-8"))
        if call_count == 1:
            joined_msgs = "\n".join(
                str(m.get("content", ""))
                for m in req_payload.get("messages", [])
                if isinstance(m, dict)
            )
            match = re.search(r"Lorebook \(source_id=(\d+)\)", joined_msgs)
            assert match is not None, (
                "Expected prompt context to include Lorebook (source_id=N)"
            )
            parsed_sid = int(match.group(1))
            assert parsed_sid != 1
            discovered_ids.append(parsed_sid)
            tc = {
                "index": 0,
                "id": "call_patch_nonone",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": parsed_sid,
                            "old_text": "Original rule.",
                            "new_text": "Updated rule.",
                            "new_title": "Lorebook v2",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Patched Lorebook to v2."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.153:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream

        async def _approve_once() -> None:
            for _ in range(100):
                approvals = getattr(app.state.chat_manager, "_approvals", {})
                for aid, item in list(approvals.items()):
                    if not item.event.is_set():
                        r = await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "approve"},
                        )
                        assert r.status_code == 200
                        return
                await asyncio.sleep(0.02)

        approver = asyncio.create_task(_approve_once())
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Update Lorebook rule",
                "notebook_id": str(nb.id),
            },
        )
        await approver
        assert resp.status_code == 200
        assert "event: tool_approval" in resp.text
        assert "--- a/Lorebook" in resp.text
        assert "+++ b/Lorebook v2" in resp.text
        assert "-Original rule." in resp.text
        assert "+Updated rule." in resp.text
        assert "Patched Lorebook to v2." in resp.text

    assert discovered_ids == [src.id]
    updated = await fake_db.get_notebook_source(nb.id, src.id)
    assert updated is not None
    assert updated.title == "Lorebook v2"
    assert "Updated rule." in updated.content
    assert updated.chunk_count >= 1


@respx.mock
async def test_chat_runner_persists_broken_out_thinking_segments_across_tool_rounds(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Two-round tool chat persists interleaved thinking/content blocks in chronological order."""
    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Broken Thinking NB")
    )
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Spec", content="Alpha spec.", source_type="markdown"
        ),
    )
    await fake_db.upsert_instance(
        "seg-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.154:8000",
        ),
    )

    call_count = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            tc = {
                "index": 0,
                "id": "call_seg_1",
                "type": "function",
                "function": {"name": "list_notebook_sources", "arguments": "{}"},
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'reasoning_content': 'Round 1 thought'}}]})}\n\n"
                f"data: {json.dumps({'choices': [{'delta': {'content': 'Checking sources.'}}]})}\n\n"
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'reasoning_content': 'Round 2 thought'}}]})}\n\n"
            f"data: {json.dumps({'choices': [{'delta': {'content': 'All done.'}, 'finish_reason': 'stop'}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.154:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Check and answer",
                "notebook_id": str(nb.id),
            },
        )
        assert resp.status_code == 200
        assert "Checking sources." in resp.text
        assert "All done." in resp.text

    convs = await fake_db.list_conversations(notebook_id=nb.id)
    assert len(convs) == 1
    msgs = await fake_db.list_chat_messages(convs[0].id)
    assistant = next(m for m in msgs if m.role == "assistant")
    assert assistant.segments == [
        {"type": "thinking", "text": "Round 1 thought"},
        {"type": "content", "text": "Checking sources."},
        {"type": "thinking", "text": "Round 2 thought"},
        {"type": "content", "text": "All done."},
    ]
    assert "Checking sources." in assistant.content and "All done." in assistant.content
    assert (
        "Round 1 thought" in assistant.reasoning
        and "Round 2 thought" in assistant.reasoning
    )


async def test_save_notebook_note_and_source_use_last_assistant_message(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """save_notebook_note and save_notebook_source copy the previous assistant reply via use_last_assistant_message."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Copy Last NB"))
    conv = await fake_db.create_conversation(title="Story Chat", notebook_id=nb.id)
    story_text = (
        '# Chapter 1 — The Anniversary Night\n\n"I\'m so sorry honey," she whispered.'
    )

    async with httpx.AsyncClient() as client:
        # No prior assistant message -> raises ValueError
        empty_schemas, empty_handlers = build_openai_builtin_tools(
            settings=test_settings,
            db=fake_db,
            http_client=client,
            enabled_groups=[],
            notebook_id=nb.id,
            conversation_id=conv.id,
            actor="tester",
        )
        assert empty_schemas
        with pytest.raises(ValueError, match="previous assistant message"):
            await empty_handlers["save_notebook_note"](
                {"title": "Chapter 1", "use_last_assistant_message": True}
            )

        await fake_db.add_chat_message(
            conv.id,
            role="assistant",
            content=story_text,
            status="completed",
        )
        # Simulate a prior failed error message and an active in-progress stub — both must be skipped
        await fake_db.add_chat_message(
            conv.id,
            role="assistant",
            content="Upstream HTTP 500: Failed to parse tool call arguments as JSON",
            status="failed",
        )
        await fake_db.add_chat_message(
            conv.id,
            role="user",
            content="Okay add this to a note titled chapter 1",
        )
        stub = await fake_db.add_chat_message(
            conv.id,
            role="assistant",
            content="placeholder",
            status="streaming",
        )

        schemas, handlers = build_openai_builtin_tools(
            settings=test_settings,
            db=fake_db,
            http_client=client,
            enabled_groups=[],
            notebook_id=nb.id,
            conversation_id=conv.id,
            exclude_message_id=stub.id,
            actor="tester",
        )
        schema_map = {
            s["function"]["name"]: s["function"]["parameters"] for s in schemas
        }
        for tool_name in ("save_notebook_note", "save_notebook_source"):
            assert "use_last_assistant_message" in schema_map[tool_name]["properties"]
            assert schema_map[tool_name]["required"] == ["title"]

        note_out = await handlers["save_notebook_note"](
            {"title": "Chapter 1", "use_last_assistant_message": True}
        )
        assert "Saved note #" in note_out
        notes = await fake_db.list_notebook_notes(nb.id)
        assert len(notes) == 1
        assert notes[0].title == "Chapter 1"
        assert notes[0].content == story_text

        src_out = await handlers["save_notebook_source"](
            {"title": "Chapter 1 Source", "use_last_assistant_message": True}
        )
        assert "Saved source #" in src_out
        sources = await fake_db.list_notebook_sources(nb.id)
        assert len(sources) == 1
        assert sources[0].content == story_text

        with pytest.raises(ValueError, match="use_last_assistant_message"):
            await handlers["save_notebook_note"]({"title": "Empty"})


@respx.mock
async def test_chat_runner_retries_once_on_malformed_tool_call_json_500(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """ChatTurnRunner retries once on llama.cpp 500 tool-call JSON parse error and caps retries at 1."""
    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Retry Tool JSON NB")
    )
    conv = await fake_db.create_conversation(
        title="Story Thread", model="qwen-32b", notebook_id=nb.id
    )
    prior_story = 'Chapter 1 prose with "quotes" and newlines.\n\nSecond paragraph.'
    await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content=prior_story,
        status="completed",
        model="qwen-32b",
    )
    await fake_db.upsert_instance(
        "retry-json-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.155:8000",
        ),
    )

    call_count = 0
    captured_payloads: list[dict[str, object]] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        if call_count == 1:
            return httpx.Response(
                500,
                json={
                    "error": {
                        "code": 500,
                        "message": (
                            "Failed to parse tool call arguments as JSON: "
                            "[json.exception.parse_error.101] missing closing quote"
                        ),
                    }
                },
            )
        if call_count == 2:
            tc = {
                "index": 0,
                "id": "call_save_note_retry",
                "type": "function",
                "function": {
                    "name": "save_notebook_note",
                    "arguments": json.dumps(
                        {"title": "Chapter 1", "use_last_assistant_message": True}
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Saved Chapter 1 to your notes."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    route = respx.post("http://192.168.1.155:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "conversation_id": str(conv.id),
                "model": "qwen-32b",
                "message": "Save this to a note titled Chapter 1",
                "notebook_id": str(nb.id),
            },
        )
        assert resp.status_code == 200
        assert "Retrying malformed tool call" in resp.text
        assert "Saved Chapter 1 to your notes." in resp.text

    assert call_count == 3
    retry_msgs = captured_payloads[1]["messages"]
    assert isinstance(retry_msgs, list)
    assert any(
        isinstance(m, dict)
        and "use_last_assistant_message=true" in str(m.get("content", ""))
        for m in retry_msgs
    )
    notes = await fake_db.list_notebook_notes(nb.id)
    assert len(notes) == 1
    assert notes[0].title == "Chapter 1"
    assert notes[0].content == prior_story

    # Second scenario: two consecutive 500s stop after 1 retry and fail cleanly
    route.mock(
        return_value=httpx.Response(
            500,
            json={
                "error": {
                    "code": 500,
                    "message": "Failed to parse tool call arguments as JSON: bad json",
                }
            },
        )
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        fail_resp = await client.post(
            "/ui/chat/send",
            data={
                "conversation_id": str(conv.id),
                "model": "qwen-32b",
                "message": "Trigger repeated 500",
                "notebook_id": str(nb.id),
            },
        )
        assert fail_resp.status_code == 200
        assert "event: error" in fail_resp.text
        assert "Upstream HTTP 500" in fail_resp.text


async def test_diff_previews_are_never_truncated_for_large_patches_and_writes(
    tmp_path: Path,
    fake_db: FakeDatabase,
) -> None:
    """Notebook and workspace diff previews preserve every line without character truncation."""
    old_lines = [
        f"LINE-{idx:04d}-START old text payload for comprehensive diff review."
        if idx == 1
        else (
            f"LINE-{idx:04d}-END tail text payload for comprehensive diff review."
            if idx == 120
            else f"line {idx:04d}: existing unchanged or updated body text in document."
        )
        for idx in range(1, 121)
    ]
    new_lines = [
        line.replace("old text payload", "new text payload")
        .replace("tail text payload", "updated tail payload")
        .replace("existing unchanged or updated", "revised")
        for line in old_lines
    ]
    old_blob = "\n".join(old_lines)
    new_blob = "\n".join(new_lines)
    assert len(old_blob) > 5000
    assert len(new_blob) > 5000

    # 1. Notebook source unified diff + missing source fallback diff
    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Untruncated Diff NB")
    )
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Large Lorebook",
            content=old_blob,
            source_type="markdown",
        ),
    )
    nb_preview = await preview_notebook_source_patch(
        fake_db,
        nb.id,
        src.id,
        old_text=old_blob,
        new_text=new_blob,
    )
    assert "... (diff truncated)" not in nb_preview
    assert "--- a/Large Lorebook" in nb_preview
    assert "+++ b/Large Lorebook" in nb_preview
    assert "@@" in nb_preview
    assert "LINE-0001-START" in nb_preview
    assert "LINE-0120-END" in nb_preview

    missing_preview = await preview_notebook_source_patch(
        fake_db,
        nb.id,
        999,
        old_text=old_blob,
        new_text=new_blob,
    )
    assert "... (diff truncated)" not in missing_preview
    assert "-LINE-0001-START" in missing_preview
    assert "+LINE-0120-END" in missing_preview

    # 2. Workspace patch_file unified diff + non-matching fallback + .env secret isolation
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes.md").write_text(old_blob, encoding="utf-8")
    (ws / ".env").write_text("SECRET_TOKEN=TOP_SECRET_VALUE\n", encoding="utf-8")

    file_patch_preview = preview_file_patch(
        str(ws),
        "notes.md",
        old_text=old_blob,
        new_text=new_blob,
    )
    assert "... (diff truncated)" not in file_patch_preview
    assert "--- a/notes.md" in file_patch_preview
    assert "+++ b/notes.md" in file_patch_preview
    assert "@@" in file_patch_preview
    assert "LINE-0001-START" in file_patch_preview
    assert "LINE-0120-END" in file_patch_preview

    fallback_patch_preview = preview_file_patch(
        str(ws),
        "notes.md",
        old_text="MISSING-ANCHOR",
        new_text=new_blob,
    )
    assert "... (diff truncated)" not in fallback_patch_preview
    assert "-MISSING-ANCHOR" in fallback_patch_preview
    assert "+LINE-0001-START" in fallback_patch_preview
    assert "+LINE-0120-END" in fallback_patch_preview

    env_patch_preview = preview_file_patch(
        str(ws),
        ".env",
        old_text=old_blob,
        new_text=new_blob,
    )
    assert "TOP_SECRET_VALUE" not in env_patch_preview
    assert "+LINE-0120-END" in env_patch_preview

    # 3. Workspace write_file new file, overwrite unified diff, and .env secret isolation
    new_write_preview = preview_file_write(str(ws), "new_doc.md", content=new_blob)
    assert "... (diff truncated)" not in new_write_preview
    assert "--- /dev/null" in new_write_preview
    assert "+++ b/new_doc.md" in new_write_preview
    assert "+LINE-0001-START" in new_write_preview
    assert "+LINE-0120-END" in new_write_preview

    overwrite_preview = preview_file_write(str(ws), "notes.md", content=new_blob)
    assert "... (diff truncated)" not in overwrite_preview
    assert "--- a/notes.md" in overwrite_preview
    assert "+++ b/notes.md" in overwrite_preview
    assert "LINE-0001-START" in overwrite_preview
    assert "LINE-0120-END" in overwrite_preview

    env_write_preview = preview_file_write(str(ws), ".env", content=new_blob)
    assert "TOP_SECRET_VALUE" not in env_write_preview
    assert "+LINE-0120-END" in env_write_preview


@respx.mock
async def test_chat_runner_tool_approval_sends_untruncated_diffs(
    tmp_path: Path,
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """SSE tool_approval events deliver full untruncated diffs for patch_file and write_file."""
    import asyncio

    ws = tmp_path / "ws"
    ws.mkdir()
    old_lines = [
        f"BEGIN-PATCH-{idx:04d} content"
        if idx == 1
        else f"END-PATCH-{idx:04d} content"
        if idx == 90
        else f"patch body line {idx:04d} with extra padding"
        for idx in range(1, 91)
    ]
    new_lines = [
        f"BEGIN-PATCH-{idx:04d} updated"
        if idx == 1
        else f"END-PATCH-{idx:04d} updated"
        if idx == 90
        else f"patch body line {idx:04d} with extra padding updated"
        for idx in range(1, 91)
    ]
    old_text = "\n".join(old_lines)
    new_text = "\n".join(new_lines)
    write_content = "\n".join(
        [
            "BEGIN-WRITE-0001 new doc",
            *[
                f"write line {idx:04d} with plenty of text padding"
                for idx in range(2, 90)
            ],
            "END-WRITE-0090 new doc",
        ]
    )
    assert len(old_text) > 3000
    assert len(write_content) > 3000
    (ws / "big.txt").write_text(old_text + "\n", encoding="utf-8")

    await fake_db.upsert_instance(
        "diff-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    call_count = 0

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            tc = {
                "index": 0,
                "id": "call_big_patch",
                "type": "function",
                "function": {
                    "name": "patch_file",
                    "arguments": json.dumps(
                        {"path": "big.txt", "old_text": old_text, "new_text": new_text}
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        if call_count == 2:
            tc = {
                "index": 0,
                "id": "call_big_write",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps(
                        {"path": "created.txt", "content": write_content}
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"All large changes reviewed."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    tool_settings = test_settings.model_copy(
        update={
            "agent_workspace_root": str(ws),
            "agent_require_tool_approval": True,
        }
    )
    app = create_app(
        settings=tool_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream

        async def _approve_loop() -> None:
            seen: set[str] = set()
            for _ in range(100):
                approvals = getattr(app.state.chat_manager, "_approvals", {})
                for aid, item in list(approvals.items()):
                    if aid not in seen and not item.event.is_set():
                        seen.add(aid)
                        r = await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "approve"},
                        )
                        assert r.status_code == 200
                if len(seen) >= 2:
                    return
                await asyncio.sleep(0.02)

        approver = asyncio.create_task(_approve_loop())
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Apply big edits",
                "builtin_tools": ["files"],
            },
        )
        await approver
        assert resp.status_code == 200

    approval_payloads = [
        json.loads(match.group(1))
        for match in re.finditer(r"event: tool_approval\ndata: ([^\n]+)", resp.text)
    ]
    assert len(approval_payloads) == 2
    by_name = {item["name"]: item for item in approval_payloads}

    patch_ev = by_name["patch_file"]
    assert patch_ev["is_diff"] is True
    assert "... (diff truncated)" not in patch_ev["preview"]
    assert "BEGIN-PATCH-0001" in patch_ev["preview"]
    assert "END-PATCH-0090" in patch_ev["preview"]

    write_ev = by_name["write_file"]
    assert write_ev["is_diff"] is True
    assert "... (diff truncated)" not in write_ev["preview"]
    assert "BEGIN-WRITE-0001" in write_ev["preview"]
    assert "END-WRITE-0090" in write_ev["preview"]


async def test_tolerant_patch_matching_and_line_range_edits(
    tmp_path: Path,
    fake_db: FakeDatabase,
) -> None:
    """Line-range edits and cascading tolerant matching work cleanly in Notebook and workspace patches."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Tolerant Patch NB"))
    content = (
        "# Scene Header\n"
        "First unique line with \u201ccurly quotes\u201d and \u2014 em dash.\n"
        "repeated line\n"
        "Context line between repeats.\n"
        "repeated line\n"
        "This paragraph is sufficiently long to test high similarity fuzzy block matching accurately.\n"
        "Second line of that paragraph with trailing words to match.\n"
        "Closing line."
    )
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Lore Chapter",
            content=content,
            source_type="markdown",
        ),
    )

    # 1. Line-range preview + replacement without old_text
    range_preview = await preview_notebook_source_patch(
        fake_db,
        nb.id,
        src.id,
        start_line=2,
        end_line=2,
        new_text="Line two replaced cleanly.",
    )
    assert "--- a/Lore Chapter" in range_preview
    assert "+++ b/Lore Chapter" in range_preview
    assert "-First unique line" in range_preview
    assert "+Line two replaced cleanly." in range_preview

    # 2. Scoped line-range disambiguation on duplicate text
    await patch_notebook_source_tool(
        fake_db,
        nb.id,
        src.id,
        start_line=4,
        end_line=6,
        old_text="repeated line",
        new_text="updated second occurrence",
    )
    after_dup = await fake_db.get_notebook_source(nb.id, src.id)
    assert after_dup is not None
    lines = after_dup.content.splitlines()
    assert lines[2] == "repeated line"
    assert lines[4] == "updated second occurrence"

    # 3. Line-number prefix stripping (Tier 2) + CRLF/trailing space normalization (Tier 3)
    await patch_notebook_source_tool(
        fake_db,
        nb.id,
        src.id,
        old_text="3: repeated line   \r\n4: Context line between repeats.\r\n",
        new_text="First repeat replaced.\nContext line kept.",
    )
    after_t23 = await fake_db.get_notebook_source(nb.id, src.id)
    assert after_t23 is not None
    assert "First repeat replaced." in after_t23.content

    # 4. Typography normalization (curly quotes & em dash -> straight quotes & dash)
    await patch_notebook_source_tool(
        fake_db,
        nb.id,
        src.id,
        old_text='First unique line with "curly quotes" and - em dash.',
        new_text="Normalized typography matched!",
    )
    after_t4 = await fake_db.get_notebook_source(nb.id, src.id)
    assert after_t4 is not None
    assert "Normalized typography matched!" in after_t4.content

    # 5. Unique fuzzy block match (>88% similarity on multi-line >40 char block) + real unified diff preview
    fuzzy_old = (
        "This paragraph is sufficiently long to test high similarity fuzzy block matching accurately!\n"
        "Second line of that paragraph with trailing words to match."
    )
    fuzzy_preview = await preview_notebook_source_patch(
        fake_db,
        nb.id,
        src.id,
        old_text=fuzzy_old,
        new_text="Fuzzy block replaced cleanly.\nSecond line updated.",
    )
    assert "@@" in fuzzy_preview
    assert "-Second line of that paragraph" in fuzzy_preview
    assert "+Fuzzy block replaced cleanly." in fuzzy_preview
    await patch_notebook_source_tool(
        fake_db,
        nb.id,
        src.id,
        old_text=fuzzy_old,
        new_text="Fuzzy block replaced cleanly.\nSecond line updated.",
    )
    after_t5 = await fake_db.get_notebook_source(nb.id, src.id)
    assert after_t5 is not None
    assert "Fuzzy block replaced cleanly." in after_t5.content
    assert after_t5.content.splitlines()[0] == "# Scene Header"
    assert after_t5.content.splitlines()[-1] == "Closing line."

    # 6. Non-matching text fails with closest-line recovery hint
    with pytest.raises(ValueError, match="not found") as exc_info:
        await patch_notebook_source_tool(
            fake_db,
            nb.id,
            src.id,
            old_text="Line two replaced completely differently wording",
            new_text="X",
        )
    assert "Closest match at lines" in str(exc_info.value)
    assert "start_line=" in str(exc_info.value)

    # 7. Workspace patch_file & preview_file_patch support line-range edits and tolerant match
    ws = tmp_path / "ws"
    ws.mkdir()
    ws_file = ws / "script.py"
    ws_file.write_text(
        'alpha = "one"\nbeta = \u201ctwo\u201d\ngamma = "three"\n', encoding="utf-8"
    )
    ws_preview = preview_file_patch(
        str(ws), "script.py", start_line=1, end_line=1, new_text='alpha = "ONE"'
    )
    assert "--- a/script.py" in ws_preview
    assert '-alpha = "one"' in ws_preview
    assert '+alpha = "ONE"' in ws_preview
    patch_file(str(ws), "script.py", start_line=2, end_line=2, new_text='beta = "TWO"')
    assert 'beta = "TWO"' in ws_file.read_text(encoding="utf-8")


@respx.mock
async def test_chat_runner_full_context_omits_redundant_read_tools_and_prevalidates_bad_patch(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Full-context Notebooks suppress redundant read/search tools and pre-validate patches before approval."""
    import asyncio

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Harness Speed NB"))
    temp_s = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(title="Temp", content="x", source_type="markdown"),
    )
    await fake_db.delete_notebook_source(nb.id, temp_s.id)
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Entrance Slices",
            content="Line 1 intro.\nLine 2 needs careful revision soon.\nLine 3 ending.",
            source_type="markdown",
        ),
    )
    assert src.id != 1

    await fake_db.upsert_instance(
        "fast-nb-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.158:8000",
        ),
    )

    call_count = 0
    seen_requests: list[dict[str, object]] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        payload = json.loads(request.content.decode("utf-8"))
        seen_requests.append(payload)
        if call_count == 1:
            tc = {
                "index": 0,
                "id": "call_bad_patch",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "old_text": "Line 2 completely different words xyz not matching",
                            "new_text": "Fixed line two.",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        if call_count == 2:
            tc = {
                "index": 0,
                "id": "call_range_patch",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "start_line": 2,
                            "end_line": 2,
                            "new_text": "Fixed line two.",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Patched line 2 cleanly."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.158:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    approved_calls: list[str] = []

    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream

        stop_approver = asyncio.Event()

        async def _approve_any() -> None:
            seen: set[str] = set()
            while not stop_approver.is_set():
                approvals = getattr(app.state.chat_manager, "_approvals", {})
                for aid, item in list(approvals.items()):
                    if aid not in seen and not item.event.is_set():
                        seen.add(aid)
                        approved_calls.append(item.tool_name)
                        r = await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "approve"},
                        )
                        assert r.status_code == 200
                await asyncio.sleep(0.02)

        approver = asyncio.create_task(_approve_any())
        try:
            resp = await client.post(
                "/ui/chat/send",
                data={
                    "model": "qwen-32b",
                    "message": "Update line 2 of Entrance Slices",
                    "notebook_id": str(nb.id),
                },
            )
        finally:
            stop_approver.set()
            await approver
        assert resp.status_code == 200

    # Full-context mode omitted read_notebook_source and search_notebook from tool schemas
    tool_names = [
        t["function"]["name"]
        for t in seen_requests[0].get("tools", [])  # type: ignore[union-attr]
        if isinstance(t, dict)
    ]
    assert "read_notebook_source" not in tool_names
    assert "search_notebook" not in tool_names
    assert "patch_notebook_source" in tool_names

    sys_blob = "\n".join(
        str(m.get("content", ""))
        for m in seen_requests[0].get("messages", [])  # type: ignore[union-attr]
        if isinstance(m, dict)
    )
    assert "COMPLETE verbatim text" in sys_blob
    assert "1: Line 1 intro." in sys_blob
    assert "2: Line 2 needs careful revision soon." in sys_blob

    # Doomed round-1 patch was rejected before approval; only the valid round-2 patch triggered approval
    assert len(approved_calls) == 1
    round2_msgs = seen_requests[1].get("messages", [])  # type: ignore[union-attr]
    tool_err = next(
        str(m.get("content", ""))
        for m in round2_msgs
        if isinstance(m, dict) and m.get("role") == "tool"
    )
    assert "not found" in tool_err
    assert "start_line=" in tool_err

    updated = await fake_db.get_notebook_source(nb.id, src.id)
    assert updated is not None
    assert updated.content.splitlines() == [
        "Line 1 intro.",
        "Fixed line two.",
        "Line 3 ending.",
    ]


async def test_batch_multi_edits_apply_atomically_and_reject_overlapping_ranges(
    tmp_path: Path,
    fake_db: FakeDatabase,
) -> None:
    """Batch edits apply bottom-to-top in one write, show combined diffs, and roll back on error."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Batch Edits NB"))
    content = "\n".join(f"Line {idx}" for idx in range(1, 11))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Ten Lines", content=content, source_type="markdown"
        ),
    )

    batch_edits = [
        {"start_line": 2, "end_line": 2, "new_text": "Two A\nTwo B\nTwo C"},
        {"start_line": 8, "end_line": 9, "new_text": "Eight-Nine merged"},
    ]
    diff_preview = await preview_notebook_source_patch(
        fake_db, nb.id, src.id, edits=batch_edits
    )
    assert "--- a/Ten Lines" in diff_preview
    assert "+++ b/Ten Lines" in diff_preview
    assert "+Two A" in diff_preview
    assert "+Two C" in diff_preview
    assert "-Line 8" in diff_preview
    assert "+Eight-Nine merged" in diff_preview

    patch_msg = await patch_notebook_source_tool(
        fake_db, nb.id, src.id, edits=batch_edits
    )
    assert "batch_line_range(2)" in patch_msg
    updated = await fake_db.get_notebook_source(nb.id, src.id)
    assert updated is not None
    assert updated.content.splitlines() == [
        "Line 1",
        "Two A",
        "Two B",
        "Two C",
        "Line 3",
        "Line 4",
        "Line 5",
        "Line 6",
        "Line 7",
        "Eight-Nine merged",
        "Line 10",
    ]

    with pytest.raises(ValueError, match="Overlapping"):
        await patch_notebook_source_tool(
            fake_db,
            nb.id,
            src.id,
            edits=[
                {"start_line": 2, "end_line": 4, "new_text": "A"},
                {"start_line": 4, "end_line": 5, "new_text": "B"},
            ],
        )

    before_atomic = updated.content
    with pytest.raises(ValueError, match="Edit #2 failed"):
        await patch_notebook_source_tool(
            fake_db,
            nb.id,
            src.id,
            edits=[
                {"old_text": "Line 5", "new_text": "Line 5 mutated"},
                {"old_text": "NONEXISTENT_TEXT_BLOCK", "new_text": "X"},
            ],
        )
    after_atomic = await fake_db.get_notebook_source(nb.id, src.id)
    assert after_atomic is not None and after_atomic.content == before_atomic

    ws = tmp_path / "ws"
    ws.mkdir()
    ws_file = ws / "multi.txt"
    ws_file.write_text("alpha\nbeta\ngamma\ndelta\nepsilon\n", encoding="utf-8")
    ws_diff = preview_file_patch(
        str(ws),
        "multi.txt",
        edits=[
            {"start_line": 1, "end_line": 1, "new_text": "ALPHA"},
            {"start_line": 4, "end_line": 5, "new_text": "DELTA-EPSILON"},
        ],
    )
    assert "-alpha" in ws_diff and "+ALPHA" in ws_diff
    assert "-delta" in ws_diff and "+DELTA-EPSILON" in ws_diff
    patch_file(
        str(ws),
        "multi.txt",
        edits=[
            {"start_line": 1, "end_line": 1, "new_text": "ALPHA"},
            {"start_line": 4, "end_line": 5, "new_text": "DELTA-EPSILON"},
        ],
    )
    assert ws_file.read_text(encoding="utf-8") == "ALPHA\nbeta\ngamma\nDELTA-EPSILON\n"


async def test_execute_tool_calls_runs_read_only_tools_concurrently(
    test_settings: Settings,
) -> None:
    """Contiguous read-only built-in tool calls execute concurrently while preserving FIFO order."""
    call_log: list[str] = []

    async def _slow_reader(label: str):
        async def _fn(args: dict[str, object]) -> str:
            del args
            await asyncio.sleep(0.12)
            call_log.append(label)
            return f"result:{label}"

        return _fn

    async def _mutator(args: dict[str, object]) -> str:
        del args
        call_log.append("save")
        return "saved:note"

    handlers = {
        "read_notebook_note": await _slow_reader("note"),
        "list_notebook_notes": await _slow_reader("notes"),
        "list_notebook_sources": await _slow_reader("sources"),
        "save_notebook_note": _mutator,
    }
    tool_calls = [
        {"id": "c1", "function": {"name": "read_notebook_note", "arguments": "{}"}},
        {"id": "c2", "function": {"name": "list_notebook_notes", "arguments": "{}"}},
        {"id": "c3", "function": {"name": "list_notebook_sources", "arguments": "{}"}},
        {"id": "c4", "function": {"name": "save_notebook_note", "arguments": "{}"}},
        {"id": "c5", "function": {"name": "list_notebook_notes", "arguments": "{}"}},
    ]

    async with httpx.AsyncClient() as http_client:
        t0 = time.monotonic()
        tool_msgs, traces = await execute_tool_calls(
            tool_calls,
            {},
            http_client=http_client,
            settings=test_settings,
            builtin_handlers=handlers,
        )
        elapsed = time.monotonic() - t0

    assert elapsed < 0.32
    assert [m["content"] for m in tool_msgs] == [
        "result:note",
        "result:notes",
        "result:sources",
        "saved:note",
        "result:notes",
    ]
    assert [t["id"] for t in traces] == ["c1", "c2", "c3", "c4", "c5"]
    assert call_log.index("save") >= 3


@respx.mock
async def test_chat_runner_fast_write_finish_and_history_compaction(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Fast-finish skips extra LLM round on write tools, and multi-round tool calls compact large args."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Speedups NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Chapters",
            content="Line 1\nLine 2\nLine 3\nLine 4",
            source_type="markdown",
        ),
    )
    await fake_db.upsert_instance(
        "speed-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.159:8000",
        ),
    )

    # Scenario A: fast_write_finish="on" skips round 2 after approved batch edit
    seen_a: list[dict[str, object]] = []

    def handler_a(request: httpx.Request) -> httpx.Response:
        seen_a.append(json.loads(request.content.decode("utf-8")))
        tc = {
            "index": 0,
            "id": "call_fast_batch",
            "type": "function",
            "function": {
                "name": "patch_notebook_source",
                "arguments": json.dumps(
                    {
                        "source_id": src.id,
                        "edits": [
                            {"start_line": 1, "end_line": 1, "new_text": "Line 1 fast"},
                            {"start_line": 4, "end_line": 4, "new_text": "Line 4 fast"},
                        ],
                    }
                ),
            },
        }
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    route = respx.post("http://192.168.1.159:8000/v1/chat/completions").mock(
        side_effect=handler_a
    )
    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        stop_ev = asyncio.Event()

        async def _auto_approve() -> None:
            seen_ids: set[str] = set()
            while not stop_ev.is_set():
                for aid, item in list(
                    getattr(app.state.chat_manager, "_approvals", {}).items()
                ):
                    if aid not in seen_ids and not item.event.is_set():
                        seen_ids.add(aid)
                        await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "approve"},
                        )
                await asyncio.sleep(0.02)

        task = asyncio.create_task(_auto_approve())
        try:
            resp_a = await client.post(
                "/ui/chat/send",
                data={
                    "model": "qwen-32b",
                    "message": "Fast update lines 1 and 4",
                    "notebook_id": str(nb.id),
                    "fast_write_finish": "on",
                },
            )
        finally:
            stop_ev.set()
            await task

    assert resp_a.status_code == 200
    assert len(seen_a) == 1
    assert "Patched source" in resp_a.text
    after_a = await fake_db.get_notebook_source(nb.id, src.id)
    assert after_a is not None
    assert after_a.content.splitlines() == [
        "Line 1 fast",
        "Line 2",
        "Line 3",
        "Line 4 fast",
    ]

    # Scenario B: without fast_write_finish, round 2 compacts huge completed write args
    large_marker = "LARGE_UNIQUE_BODY_SEGMENT_" + ("Z" * 1200)
    seen_b: list[dict[str, object]] = []

    def handler_b(request: httpx.Request) -> httpx.Response:
        seen_b.append(json.loads(request.content.decode("utf-8")))
        if len(seen_b) == 1:
            tc = {
                "index": 0,
                "id": "call_compact_1",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "start_line": 2,
                            "end_line": 2,
                            "new_text": large_marker,
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Round 2 finished cleanly."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    route.mock(side_effect=handler_b)
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        stop_ev_b = asyncio.Event()

        async def _auto_approve_b() -> None:
            seen_ids: set[str] = set()
            while not stop_ev_b.is_set():
                for aid, item in list(
                    getattr(app.state.chat_manager, "_approvals", {}).items()
                ):
                    if aid not in seen_ids and not item.event.is_set():
                        seen_ids.add(aid)
                        await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "approve"},
                        )
                await asyncio.sleep(0.02)

        task_b = asyncio.create_task(_auto_approve_b())
        try:
            resp_b = await client.post(
                "/ui/chat/send",
                data={
                    "model": "qwen-32b",
                    "message": "Write large section and continue",
                    "notebook_id": str(nb.id),
                },
            )
        finally:
            stop_ev_b.set()
            await task_b

    assert resp_b.status_code == 200
    assert len(seen_b) == 2
    assert "Round 2 finished cleanly." in resp_b.text
    round2_serialized = json.dumps(seen_b[1]["messages"])
    assert "<applied " in round2_serialized
    assert "ZZZZZZZZZZZZ" not in json.dumps(
        next(
            m["tool_calls"]
            for m in seen_b[1]["messages"]  # type: ignore[union-attr]
            if isinstance(m, dict) and m.get("tool_calls")
        )
    )


@respx.mock
async def test_patch_full_replace_clamped_end_line_rename_and_actionable_errors(
    tmp_path: Path,
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Verify replace_all=True, EOF end_line clamping, title-only renames, and actionable hints."""
    # 1. parse_optional_bool handles bool/int/str safely
    for truthy in (True, "true", "TRUE", "1", "yes", "on", 1):
        assert parse_optional_bool(truthy) is True
    for falsy in (False, "false", "FALSE", "0", "no", "off", None, "", 0):
        assert parse_optional_bool(falsy) is False

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Full Replace NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Original Source",
            content="Alpha\nBeta\nGamma",
            source_type="markdown",
        ),
    )

    # 2. Missing target returns actionable error mentioning exact line count and replace_all=true
    with pytest.raises(ValueError, match=r"content has 3 lines.*replace_all=true"):
        await patch_notebook_source_tool(fake_db, nb.id, src.id, new_text="Replacement")

    # 3. Full replacement via replace_all=True
    empty_err = await prevalidate_notebook_source_patch(
        fake_db, nb.id, src.id, new_text="   ", replace_all=True
    )
    assert empty_err == "Resulting source content cannot be empty."

    assert (
        await prevalidate_notebook_source_patch(
            fake_db, nb.id, src.id, new_text="Brand new doc\nLine 2", replace_all=True
        )
        is None
    )
    preview = await preview_notebook_source_patch(
        fake_db, nb.id, src.id, new_text="Brand new doc\nLine 2", replace_all=True
    )
    assert "--- a/Original Source" in preview
    assert "+++ b/Original Source" in preview
    assert "+Brand new doc" in preview

    replace_out = await patch_notebook_source_tool(
        fake_db, nb.id, src.id, new_text="Brand new doc\nLine 2", replace_all=True
    )
    assert "via replace_all" in replace_out
    updated = await fake_db.get_notebook_source(nb.id, src.id)
    assert updated is not None and updated.content == "Brand new doc\nLine 2"

    # 4. Oversized end_line clamping (single and batch) while out-of-bounds/inverted still error
    clamped_out = await patch_notebook_source_tool(
        fake_db,
        nb.id,
        src.id,
        start_line=1,
        end_line=9999,
        new_text="Clamped full replace",
    )
    assert "via line_range" in clamped_out
    after_clamp = await fake_db.get_notebook_source(nb.id, src.id)
    assert after_clamp is not None and after_clamp.content == "Clamped full replace"

    multi_src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Four Lines",
            content="One\nTwo\nThree\nFour",
            source_type="markdown",
        ),
    )
    with pytest.raises(ValueError, match="out of bounds"):
        await patch_notebook_source_tool(
            fake_db, nb.id, multi_src.id, start_line=999, end_line=1000, new_text="X"
        )
    with pytest.raises(ValueError, match="out of bounds"):
        await patch_notebook_source_tool(
            fake_db, nb.id, multi_src.id, start_line=3, end_line=1, new_text="X"
        )

    # Batch edits clamp last non-overlapping end_line past EOF cleanly
    batch_clamped = await patch_notebook_source_tool(
        fake_db,
        nb.id,
        multi_src.id,
        edits=[
            {"start_line": 1, "end_line": 1, "new_text": "ONE"},
            {"start_line": 3, "end_line": 9999, "new_text": "THREE-FOUR"},
        ],
    )
    assert "batch_line_range(2)" in batch_clamped
    batch_after = await fake_db.get_notebook_source(nb.id, multi_src.id)
    assert batch_after is not None and batch_after.content == "ONE\nTwo\nTHREE-FOUR"

    with pytest.raises(ValueError, match="Overlapping"):
        await patch_notebook_source_tool(
            fake_db,
            nb.id,
            multi_src.id,
            edits=[
                {"start_line": 1, "end_line": 9999, "new_text": "A"},
                {"start_line": 2, "end_line": 3, "new_text": "B"},
            ],
        )

    # 5. Title-only rename
    assert (
        await prevalidate_notebook_source_patch(
            fake_db, nb.id, src.id, new_title="Renamed Source"
        )
        is None
    )
    rename_preview = await preview_notebook_source_patch(
        fake_db, nb.id, src.id, new_title="Renamed Source"
    )
    assert rename_preview.startswith("Rename source #")
    assert "Renamed Source" in rename_preview
    rename_out = await patch_notebook_source_tool(
        fake_db, nb.id, src.id, new_title="Renamed Source"
    )
    assert "via rename" in rename_out
    renamed = await fake_db.get_notebook_source(nb.id, src.id)
    assert renamed is not None
    assert renamed.title == "Renamed Source"
    assert renamed.content == "Clamped full replace"

    # 6. Workspace patch_file with replace_all=True and clamped end_line
    ws = tmp_path / "ws"
    ws.mkdir()
    ws_file = ws / "doc.md"
    ws_file.write_text("old one\nold two\n", encoding="utf-8")
    patch_file(str(ws), "doc.md", new_text="brand new file\n", replace_all=True)
    assert ws_file.read_text(encoding="utf-8") == "brand new file\n"
    patch_file(
        str(ws),
        "doc.md",
        start_line=1,
        end_line=9999,
        new_text="clamped ws file\n",
    )
    assert ws_file.read_text(encoding="utf-8") == "clamped ws file\n"

    # 7. E2E /ui/chat/send recovery: missing target prevalidation skips approval & hints replace_all=true
    await fake_db.upsert_instance(
        "full-replace-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.159:8000",
        ),
    )
    seen_payloads: list[dict[str, object]] = []
    approval_count = 0

    def handler_e2e(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        if len(seen_payloads) == 1:
            tc = {
                "index": 0,
                "id": "call_missing_target",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "new_text": "Full E2E replacement",
                        }
                    ),
                },
            }
        else:
            tc = {
                "index": 0,
                "id": "call_replace_all",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "new_text": "Full E2E replacement",
                            "replace_all": True,
                        }
                    ),
                },
            }
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.159:8000/v1/chat/completions").mock(
        side_effect=handler_e2e
    )
    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        stop_ev = asyncio.Event()

        async def _auto_approve_once() -> None:
            nonlocal approval_count
            seen_ids: set[str] = set()
            while not stop_ev.is_set():
                for aid, item in list(
                    getattr(app.state.chat_manager, "_approvals", {}).items()
                ):
                    if aid not in seen_ids and not item.event.is_set():
                        seen_ids.add(aid)
                        approval_count += 1
                        await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "approve"},
                        )
                await asyncio.sleep(0.02)

        task = asyncio.create_task(_auto_approve_once())
        try:
            resp = await client.post(
                "/ui/chat/send",
                data={
                    "model": "qwen-32b",
                    "message": "Replace the whole renamed source",
                    "notebook_id": str(nb.id),
                    "fast_write_finish": "on",
                },
            )
        finally:
            stop_ev.set()
            await task

    assert resp.status_code == 200
    assert len(seen_payloads) == 2
    assert approval_count == 1
    round2_tool_msg = next(
        m["content"]
        for m in seen_payloads[1]["messages"]  # type: ignore[union-attr]
        if isinstance(m, dict) and m.get("role") == "tool"
    )
    assert "replace_all=true" in str(round2_tool_msg)
    assert "content has 1 lines" in str(round2_tool_msg)
    assert "Patched source" in resp.text
    final_src = await fake_db.get_notebook_source(nb.id, src.id)
    assert final_src is not None and final_src.content == "Full E2E replacement"


def test_select_context_window_respects_reserved_tokens() -> None:
    """select_context_window subtracts reserved_tokens (sources + tools) before keeping history."""
    from datetime import UTC, datetime

    from llm_proxy.models import ChatMessage
    from llm_proxy.ui.chat_service import select_context_window

    now = datetime.now(UTC)
    history = [
        ChatMessage(
            id=idx,
            conversation_id=1,
            role="user" if idx % 2 else "assistant",
            content=("word " * 200).strip(),
            created_at=now,
        )
        for idx in range(1, 7)
    ]
    dropped_none, kept_none = select_context_window(
        history,
        system_prompt="System.",
        summary="",
        context_length=4096,
    )
    dropped_res, kept_res = select_context_window(
        history,
        system_prompt="System.",
        summary="",
        context_length=4096,
        reserved_tokens=2000,
    )
    assert len(kept_res) < len(kept_none)
    assert len(dropped_res) > len(dropped_none)
    assert kept_res[-1].id == history[-1].id


@respx.mock
async def test_chat_runner_retries_with_compaction_on_exceed_context_size_error(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """HTTP 400 exceed_context_size_error clamps context_length to n_ctx, compacts, and retries."""
    await fake_db.upsert_instance(
        "router-llama",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-router",
            llm_base_url="http://192.168.1.160:8080",
            model_context_lengths={"qwen-router": 262144},
        ),
    )
    conv = await fake_db.create_conversation(title="Long Chat", model="qwen-router")
    for idx in range(6):
        await fake_db.add_chat_message(
            conv.id,
            role="user" if idx % 2 == 0 else "assistant",
            content=f"Turn {idx}: " + ("alpha beta gamma delta " * 120),
            status="completed",
            model="qwen-router",
        )

    seen_calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_calls.append(payload)
        if payload.get("stream") is False:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Compacted rolling summary.",
                            }
                        }
                    ]
                },
            )
        if len(seen_calls) == 1:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": "request (6500 tokens) exceeds the available context size (4096 tokens), try increasing it",
                        "type": "exceed_context_size_error",
                        "n_prompt_tokens": 6500,
                        "n_ctx": 4096,
                    }
                },
            )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': 'Recovered after compact!'}}]})}\n\n"
            f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.160:8080/v1/chat/completions").mock(
        side_effect=handler
    )
    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "conversation_id": str(conv.id),
                "model": "qwen-router",
                "message": "Continue from here",
            },
        )

    assert resp.status_code == 200
    assert "Recovered after compact!" in resp.text
    # Call 1: initial overflowed stream; Call 2: non-stream summary; Call 3: compacted retry stream
    assert len(seen_calls) == 3
    retry_msgs = seen_calls[2]["messages"]  # type: ignore[index]
    assert isinstance(retry_msgs, list)
    assert len(retry_msgs) < len(seen_calls[0]["messages"])  # type: ignore[arg-type]
    assert any(
        isinstance(m, dict)
        and m.get("role") == "system"
        and "Compacted rolling summary." in str(m.get("content", ""))
        for m in retry_msgs
    )


@respx.mock
async def test_chat_runner_places_notebook_rag_in_system_prompt(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Notebook RAG context is placed in the system prompt ahead of conversation history."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="KV Cache NB"))
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Chapter 1",
            content="\n".join(
                f"Line {i}: silver dragon in the cavern." for i in range(1, 140)
            ),
            source_type="markdown",
        ),
    )
    await fake_db.upsert_instance(
        "kv-llama",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="gemma-4",
            llm_base_url="http://192.168.1.161:8080",
            model_context_lengths={"gemma-4": 32768},
        ),
    )
    conv = await fake_db.create_conversation(
        title="KV Thread",
        model="gemma-4",
        system_prompt="You are a concise editor.",
        notebook_id=nb.id,
    )
    await fake_db.add_chat_message(
        conv.id,
        role="user",
        content="Earlier question about the cavern.",
        status="completed",
        model="gemma-4",
    )
    await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Earlier answer about the cavern.",
        status="completed",
        model="gemma-4",
    )

    seen_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': 'Slice 3 bullets ready.'}}]})}\n\n"
            f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.161:8080/v1/chat/completions").mock(
        side_effect=handler
    )
    capped_settings = test_settings.model_copy(
        update={"notebook_full_context_max_tokens": 500}
    )
    app = create_app(
        settings=capped_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "conversation_id": str(conv.id),
                "model": "gemma-4",
                "system_prompt": "You are a concise editor.",
                "message": "Give me bullet points for silver dragon",
                "notebook_id": str(nb.id),
            },
        )

    assert resp.status_code == 200
    assert len(seen_payloads) == 1
    msgs = seen_payloads[0]["messages"]  # type: ignore[index]
    assert isinstance(msgs, list)
    # System prompt + Notebook RAG block precede the verbatim conversation history
    assert msgs[0] == {"role": "system", "content": "You are a concise editor."}
    assert msgs[1]["role"] == "system"
    assert "Notebook Sources" in msgs[1]["content"]
    assert msgs[2] == {"role": "user", "content": "Earlier question about the cavern."}
    assert msgs[3] == {
        "role": "assistant",
        "content": "Earlier answer about the cavern.",
    }
    assert msgs[-1] == {
        "role": "user",
        "content": "Give me bullet points for silver dragon",
    }


@respx.mock
async def test_chat_runner_emits_and_persists_prefill_and_decode_metrics(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """ChatTurnRunner emits prefill/decode metrics in done event and persists a metrics segment."""
    await fake_db.upsert_instance(
        "metrics-llama",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="gemma-4",
            llm_base_url="http://192.168.1.162:8080",
        ),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': 'Hello world'}}]})}\n\n"
            + f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'timings': {'prompt_n': 1240, 'prompt_ms': 2420.0, 'cache_n': 980, 'predicted_n': 184, 'predicted_ms': 4470.0}})}\n\n"
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.162:8080/v1/chat/completions").mock(
        side_effect=handler
    )
    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={"model": "gemma-4", "message": "Say hello"},
        )

    assert resp.status_code == 200
    assert "Prefill: 1,240 tok @ 512.4 tok/s (2.42s, 980 cached)" in resp.text
    assert "Decode: 184 tok @ 41.2 tok/s (4.47s)" in resp.text
    convs = await fake_db.list_conversations()
    msgs = await fake_db.list_chat_messages(convs[0].id)
    asst_msgs = [m for m in msgs if m.role == "assistant"]
    assert asst_msgs
    assert (
        "Prefill: 1,240 tok @ 512.4 tok/s (2.42s, 980 cached)"
        in asst_msgs[-1].metrics_text
    )
    assert "Decode: 184 tok @ 41.2 tok/s (4.47s)" in asst_msgs[-1].metrics_text


@respx.mock
async def test_chat_runner_approval_feedback_back_and_forth_and_persists_cards(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Approval feedback sends user notes back to LLM for revision and persists approval cards in segments."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Feedback NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Chapter 1",
            content="Line 1 original\nLine 2 original",
            source_type="markdown",
        ),
    )
    await fake_db.upsert_instance(
        "fb-llama",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="gemma-4",
            llm_base_url="http://192.168.1.163:8080",
        ),
    )

    seen_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        idx = len(seen_payloads)
        new_txt = "Line 1 first draft" if idx == 1 else "Line 1 bullet point"
        tc = {
            "index": 0,
            "id": f"call_fb_{idx}",
            "type": "function",
            "function": {
                "name": "patch_notebook_source",
                "arguments": json.dumps(
                    {
                        "source_id": src.id,
                        "start_line": 1,
                        "end_line": 1,
                        "new_text": new_txt,
                    }
                ),
            },
        }
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.163:8080/v1/chat/completions").mock(
        side_effect=handler
    )
    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        stop_ev = asyncio.Event()
        decisions: list[str] = []

        async def _respond_approvals() -> None:
            seen_ids: set[str] = set()
            while not stop_ev.is_set():
                for aid, item in list(
                    getattr(app.state.chat_manager, "_approvals", {}).items()
                ):
                    if aid not in seen_ids and not item.event.is_set():
                        seen_ids.add(aid)
                        if len(seen_ids) == 1:
                            decisions.append("feedback")
                            await client.post(
                                f"/ui/chat/tool-approval/{aid}",
                                data={
                                    "decision": "feedback",
                                    "feedback": "Make it a bullet point instead",
                                },
                            )
                        else:
                            decisions.append("approve")
                            await client.post(
                                f"/ui/chat/tool-approval/{aid}",
                                data={"decision": "approve"},
                            )
                await asyncio.sleep(0.02)

        task = asyncio.create_task(_respond_approvals())
        try:
            resp = await client.post(
                "/ui/chat/send",
                data={
                    "model": "gemma-4",
                    "message": "Update line 1",
                    "notebook_id": str(nb.id),
                    "fast_write_finish": "on",
                },
            )
        finally:
            stop_ev.set()
            await task

        assert resp.status_code == 200
        assert decisions == ["feedback", "approve"]
        assert len(seen_payloads) == 2
        tool_feedback_msg = next(
            m["content"]
            for m in seen_payloads[1]["messages"]  # type: ignore[union-attr]
            if isinstance(m, dict) and m.get("role") == "tool"
        )
        assert "Make it a bullet point instead" in str(tool_feedback_msg)

        final_src = await fake_db.get_notebook_source(nb.id, src.id)
        assert final_src is not None
        assert final_src.content == "Line 1 bullet point\nLine 2 original"

        convs = await fake_db.list_conversations(notebook_id=nb.id)
        msgs = await fake_db.list_chat_messages(convs[0].id)
        asst = [m for m in msgs if m.role == "assistant"][-1]
        approval_segs = [s for s in asst.segments if s.get("type") == "approval"]
        assert len(approval_segs) == 2
        assert approval_segs[0]["status"] == "feedback"
        assert approval_segs[0]["feedback"] == "Make it a bullet point instead"
        assert approval_segs[1]["status"] == "approved"

        # Persistent approval cards render on SSR page reload
        reload_r = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=chat&conversation_id={convs[0].id}"
        )
        assert reload_r.status_code == 200
        assert "chat-approval-card" in reload_r.text
        assert "Make it a bullet point instead" in reload_r.text


@respx.mock
async def test_chat_runner_releases_gpu_slot_while_awaiting_tool_approval(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Pausing on human tool approval releases NodeQueue slot while keeping the power lease active."""
    from llm_proxy.dispatch import get_node_queue

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Slot Check NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="NoteDoc",
            content="Old line.",
            source_type="markdown",
        ),
    )
    await fake_db.upsert_instance(
        "inst-slot",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="gemma-4",
            llm_base_url="http://192.168.1.164:8000",
            max_active=1,
            max_queued=0,
        ),
    )

    turn_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn_calls
        turn_calls += 1
        if turn_calls == 1:
            tc = {
                "index": 0,
                "id": "call_slot_patch",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "old_text": "Old line.",
                            "new_text": "New line.",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            'data: {"choices":[{"delta":{"content":"Done after approval."},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.164:8000/v1/chat/completions").mock(
        side_effect=handler
    )
    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        slot_was_free_during_wait = False
        leases_held_during_wait = 0

        async def _verify_slot_and_approve() -> None:
            nonlocal slot_was_free_during_wait, leases_held_during_wait
            for _ in range(100):
                approvals = getattr(app.state.chat_manager, "_approvals", {})
                for aid, item in list(approvals.items()):
                    if not item.event.is_set():
                        nq = get_node_queue(app.state, "instance:inst-slot", 1, 0)
                        leases_held_during_wait = await fake_db.count_active_leases(
                            "gpu-1"
                        )
                        async with nq.acquire():
                            slot_was_free_during_wait = True
                        r = await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "approve"},
                        )
                        assert r.status_code == 200
                        return
                await asyncio.sleep(0.02)

        approver = asyncio.create_task(_verify_slot_and_approve())
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "gemma-4",
                "message": "Edit NoteDoc",
                "notebook_id": str(nb.id),
                "fast_write_finish": "",
            },
        )
        await approver
        assert resp.status_code == 200
        assert "Done after approval." in resp.text

    assert slot_was_free_during_wait is True
    assert leases_held_during_wait >= 1
    assert await fake_db.count_active_leases("gpu-1") == 0
    updated_src = await fake_db.get_notebook_source(nb.id, src.id)
    assert updated_src is not None and updated_src.content == "New line."


@respx.mock
async def test_approved_patch_reuses_prevalidated_preview_without_extra_source_read(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """patch_notebook_source fetches source once for prevalidate+preview and skips duplicate read."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Single-Pass NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Doc",
            content="Alpha\nBeta\nGamma",
            source_type="markdown",
        ),
    )
    await fake_db.upsert_instance(
        "inst-pass",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="gemma-4",
            llm_base_url="http://192.168.1.165:8000",
        ),
    )

    turn = 0

    def llm_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        tc = {
            "index": 0,
            "id": "call_sp",
            "type": "function",
            "function": {
                "name": "patch_notebook_source",
                "arguments": json.dumps(
                    {
                        "source_id": src.id,
                        "old_text": "Beta",
                        "new_text": "Beta v2",
                    }
                ),
            },
        }
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}, 'finish_reason': 'tool_calls'}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.165:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )
    get_src_calls = 0
    orig_get_source = fake_db.get_notebook_source

    async def _counting_get_source(nid: int, sid: int):
        nonlocal get_src_calls
        get_src_calls += 1
        return await orig_get_source(nid, sid)

    fake_db.get_notebook_source = _counting_get_source  # type: ignore[method-assign]

    app = create_app(
        settings=test_settings.model_copy(update={"agent_require_tool_approval": True}),
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream

        async def _approve() -> None:
            for _ in range(100):
                for aid, item in list(
                    getattr(app.state.chat_manager, "_approvals", {}).items()
                ):
                    if not item.event.is_set():
                        await client.post(
                            f"/ui/chat/tool-approval/{aid}",
                            data={"decision": "approve"},
                        )
                        return
                await asyncio.sleep(0.02)

        approver = asyncio.create_task(_approve())
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "gemma-4",
                "message": "Update Doc",
                "notebook_id": str(nb.id),
                "fast_write_finish": "on",
            },
        )
        await approver
        assert resp.status_code == 200
        assert "event: tool_approval" in resp.text
        assert "-Beta" in resp.text
        assert "+Beta v2" in resp.text

    # 1 read for prepare_notebook_source_patch (prevalidate+preview), plus patch_notebook_source_tool
    # + update_notebook_source inside FakeDatabase; strictly fewer than the old prevalidate+preview+patch chain.
    assert get_src_calls <= 3
    updated = await orig_get_source(nb.id, src.id)
    assert updated is not None and "Beta v2" in updated.content


async def test_build_openai_tools_for_servers_skips_api_key_lookup_when_absent(
    fake_db: FakeDatabase,
) -> None:
    """build_openai_tools_for_servers resolves servers concurrently and skips empty API key fetches."""
    from llm_proxy.models import McpServerUpsertRequest
    from llm_proxy.ui.mcp_tools import build_openai_tools_for_servers

    await fake_db.upsert_mcp_server(
        "srv-no-key",
        McpServerUpsertRequest(
            transport="streamable_http",
            base_url="http://192.168.1.50:8080/mcp",
            enabled=True,
        ),
    )
    await fake_db.set_mcp_server_tools(
        "srv-no-key",
        [{"name": "ping", "description": "Ping", "inputSchema": {"type": "object"}}],
    )
    await fake_db.upsert_mcp_server(
        "srv-with-key",
        McpServerUpsertRequest(
            transport="streamable_http",
            base_url="http://192.168.1.51:8080/mcp",
            enabled=True,
            api_key="tok-123",
        ),
    )
    await fake_db.set_mcp_server_tools(
        "srv-with-key",
        [{"name": "query", "description": "Query", "inputSchema": {"type": "object"}}],
    )

    key_lookups: list[str] = []
    orig_get_key = fake_db.get_mcp_server_api_key

    async def _counting_get_key(name: str) -> str:
        key_lookups.append(name)
        return await orig_get_key(name)

    fake_db.get_mcp_server_api_key = _counting_get_key  # type: ignore[method-assign]

    tools, registry = await build_openai_tools_for_servers(
        fake_db, ["srv-no-key", "srv-with-key", "srv-no-key"]
    )
    assert len(tools) == 2
    assert key_lookups == ["srv-with-key"]
    assert registry["srv-no-key__ping"][2] == ""
    assert registry["srv-with-key__query"][2] == "tok-123"


@respx.mock
async def test_chat_runner_forwards_active_source_id_and_emits_source_updated_sse(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """active_source_id is included in system context and source patches emit notebook_source_updated."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Workbench Sync NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="chapter1.md",
            content="Original line one.\nOriginal line two.",
            source_type="markdown",
        ),
    )
    await fake_db.upsert_instance(
        "sync-llama",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="gemma-4",
            llm_base_url="http://192.168.1.163:8080",
        ),
    )

    seen_payloads: list[dict[str, object]] = []
    call_num = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_num
        call_num += 1
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        if call_num == 1:
            tc = {
                "index": 0,
                "id": "call_patch_1",
                "type": "function",
                "function": {
                    "name": "patch_notebook_source",
                    "arguments": json.dumps(
                        {
                            "source_id": src.id,
                            "old_text": "Original line two.",
                            "new_text": "Revised line two.",
                        }
                    ),
                },
            }
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [tc]}}]})}\n\n"
                + f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]})}\n\n"
                + "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': 'Updated chapter1.md.'}}]})}\n\n"
            + f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
            + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    respx.post("http://192.168.1.163:8080/v1/chat/completions").mock(
        side_effect=handler
    )
    no_approval_settings = test_settings.model_copy(
        update={"agent_require_tool_approval": False}
    )
    app = create_app(
        settings=no_approval_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "gemma-4",
                "message": "Update the second line in this file",
                "notebook_id": str(nb.id),
                "active_source_id": str(src.id),
            },
        )

    assert resp.status_code == 200
    assert seen_payloads
    sys_texts = [
        m["content"]
        for m in seen_payloads[0]["messages"]  # type: ignore[index]
        if m["role"] == "system"
    ]
    assert any(f"source_id={src.id}" in t and "chapter1.md" in t for t in sys_texts)
    assert "event: notebook_source_updated" in resp.text
    assert (
        f'"source_ids": [{src.id}]' in resp.text
        or f'"source_ids":[{src.id}]' in resp.text
    )

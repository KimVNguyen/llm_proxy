"""Phase 6 BDD (Given/When/Then) tests for the 3-pane Notebooks workspace."""

import json

import httpx
import respx

from llm_proxy.config import Settings
from llm_proxy.models import (
    InstanceUpsertRequest,
    NotebookSourceCreateRequest,
    NotebookUpsertRequest,
)
from llm_proxy.server import create_app
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager


def _ui_client(
    *,
    settings: Settings,
    db: FakeDatabase,
    pm: FakePowerManager,
    batch_enqueue: FakeBatchEnqueue,
) -> tuple[object, httpx.AsyncClient]:
    app = create_app(
        settings=settings,
        db=db,
        power_manager=pm,
        batch_enqueue_fn=batch_enqueue,
        mount_ui_app=True,
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"HX-Request": "true"},
    )
    return app, client


@respx.mock
async def test_bdd_notebook_workspace_sources_grounded_chat_and_notes(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given a Notebook workspace, user adds/toggles sources, chats with citations, and pins/generates notes."""
    await fake_db.upsert_instance(
        "chat-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )

    llm_calls: list[dict[str, object]] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        llm_calls.append(payload)
        if payload.get("stream"):
            sse = (
                b'data: {"choices":[{"delta":{"content":"Aldervale is ruled by the Harbor Guild [1]."},'
                b'"finish_reason":"stop"}]}\n\n'
                b"data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "## Summary\nHarbor Guild governs Aldervale [1]."}}]},
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(side_effect=llm_handler)

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with httpx.AsyncClient() as upstream, app.router.lifespan_context(app), client:
        app.state.http_client = upstream

        tab = await client.get("/ui/?tab=notebooks")
        assert tab.status_code == 200
        assert "Notebooks" in tab.text
        assert 'class="alert' not in tab.text

        created = await client.post(
            "/ui/partials/notebooks",
            data={"title": "World Lore", "description": "Setting notes"},
        )
        assert created.status_code == 200
        assert "World Lore" in created.text
        nb_id = (await fake_db.list_notebooks())[0].id

        # Upload a source inside the Notebook
        added_src = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources",
            data={
                "title": "Harbor Charter",
                "document_text": "Aldervale is ruled by the Harbor Guild.",
            },
        )
        assert added_src.status_code == 200
        assert "Harbor Charter" in added_src.text

        # Chat inside the Notebook -> injects source and emits SSE sources event
        chat_resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Who rules Aldervale?",
                "notebook_id": str(nb_id),
            },
        )
        assert chat_resp.status_code == 200
        assert "Harbor Guild [1]" in chat_resp.text
        assert "event: sources" in chat_resp.text
        assert "Harbor Guild" in json.dumps(llm_calls[0]["messages"])

        # Uncheck the source -> no longer injected
        src_id = (await fake_db.list_notebook_sources(nb_id))[0].id
        toggled = await client.post(f"/ui/partials/notebooks/{nb_id}/sources/{src_id}/toggle")
        assert toggled.status_code == 200
        llm_calls.clear()
        muted_resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Who rules Aldervale?",
                "notebook_id": str(nb_id),
            },
        )
        assert muted_resp.status_code == 200
        assert "Harbor Guild" not in json.dumps(llm_calls[0]["messages"])

        # Re-enable source and generate a Briefing Note
        await client.post(f"/ui/partials/notebooks/{nb_id}/sources/{src_id}/toggle")
        note_resp = await client.post(
            f"/ui/partials/notebooks/{nb_id}/notes/generate",
            data={"note_type": "summary", "model": "qwen-32b"},
        )
        assert note_resp.status_code == 200
        assert "Summary" in note_resp.text

        # Expected failure: empty notebook title shows friendly error alert
        bad_nb = await client.post("/ui/partials/notebooks", data={"title": "   "})
        assert bad_nb.status_code == 200
        assert 'class="alert alert-error"' in bad_nb.text


async def test_bdd_notebook_rejects_bad_source_file_cleanly(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Uploading an unsupported file into a Notebook shows a scrubbed error alert."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Docs"))
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(title="Seed", content="Initial note.", source_type="text"),
    )
    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        bad = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources",
            files={"file": ("script.exe", b"MZ", "application/octet-stream")},
        )
        assert bad.status_code == 200
        assert 'class="alert alert-error"' in bad.text


@respx.mock
async def test_bdd_sidebar_unified_chats_and_notebooks_create_rename_and_isolation(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Sidebar renders + New Chat / + New Notebook, renames notebooks, and isolates chats."""
    await fake_db.upsert_instance(
        "chat-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"Scoped reply."},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )
    )

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with httpx.AsyncClient() as upstream, app.router.lifespan_context(app), client:
        app.state.http_client = upstream

        chat_page = await client.get("/ui/?tab=chat")
        assert chat_page.status_code == 200
        assert 'id="sidebar-new-menu"' in chat_page.text
        assert "New Chat" in chat_page.text
        assert "New Notebook" in chat_page.text
        footer_section = chat_page.text.split('<nav class="sidebar-footer">', 1)[1].split("</nav>", 1)[0]
        assert "Notebooks" not in footer_section

        # Create notebook via sidebar action -> OOB sidebar + HX-Push-Url
        created = await client.post("/ui/partials/notebooks/new")
        assert created.status_code == 200
        nbs = await fake_db.list_notebooks()
        assert len(nbs) == 1
        nb = nbs[0]
        assert nb.title == "New Notebook"
        assert created.headers.get("hx-push-url") == f"/ui/?tab=notebooks&notebook_id={nb.id}"
        assert 'id="notebooks-panel"' in created.text
        assert 'hx-swap-oob="outerHTML"' in created.text
        assert f"notebook_id={nb.id}" in created.text

        # Inline rename notebook -> returns updated #sidebar-chats
        renamed = await client.post(
            f"/ui/partials/notebooks/{nb.id}/rename",
            data={"title": "Renamed Notebook"},
        )
        assert renamed.status_code == 200
        assert "Renamed Notebook" in renamed.text
        updated_nb = await fake_db.get_notebook(nb.id)
        assert updated_nb is not None and updated_nb.title == "Renamed Notebook"

        # Empty/whitespace rename preserves existing title
        blank_rename = await client.post(
            f"/ui/partials/notebooks/{nb.id}/rename",
            data={"title": "   "},
        )
        assert blank_rename.status_code == 200
        still_nb = await fake_db.get_notebook(nb.id)
        assert still_nb is not None and still_nb.title == "Renamed Notebook"

        # Notebook chat stays scoped to notebook and does not leak into Recent standalone chats
        await fake_db.add_notebook_source(
            nb.id,
            NotebookSourceCreateRequest(title="Guide", content="Scoped fact.", source_type="text"),
        )
        chat_resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Notebook-only question",
                "notebook_id": str(nb.id),
            },
        )
        assert chat_resp.status_code == 200

        sidebar_resp = await client.get("/ui/partials/chat/sidebar")
        assert sidebar_resp.status_code == 200
        assert "Renamed Notebook" in sidebar_resp.text
        assert "Notebook-only question" not in sidebar_resp.text

        # Expected failure: missing notebook rename returns 404
        missing_rename = await client.post(
            "/ui/partials/notebooks/99999/rename",
            data={"title": "Ghost"},
        )
        assert missing_rename.status_code == 404

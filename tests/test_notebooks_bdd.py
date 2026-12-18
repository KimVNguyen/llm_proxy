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
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "## Summary\nHarbor Guild governs Aldervale [1]."
                        }
                    }
                ]
            },
        )

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        side_effect=llm_handler
    )

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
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
        assert f"notebook_id={nb_id}&amp;view=sources" in created.text
        assert f"notebook_id={nb_id}&amp;view=notes" in created.text

        sources_view = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb_id}&view=sources"
        )
        assert sources_view.status_code == 200
        assert "Add Source" in sources_view.text

        notes_view = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb_id}&view=notes"
        )
        assert notes_view.status_code == 200
        assert "Save Note" in notes_view.text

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
        toggled = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources/{src_id}/toggle"
        )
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
        NotebookSourceCreateRequest(
            title="Seed", content="Initial note.", source_type="text"
        ),
    )
    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        # Valid .md file upload via multipart form (regression for Starlette UploadFile)
        ok_upload = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources",
            files={
                "file": (
                    "lore.md",
                    b"# Master Story\n\n## Premise\nGrounded drama.",
                    "text/markdown",
                )
            },
        )
        assert ok_upload.status_code == 200
        assert 'class="alert alert-success"' in ok_upload.text
        assert "lore" in ok_upload.text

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
    async with (
        httpx.AsyncClient() as upstream,
        app.router.lifespan_context(app),
        client,
    ):
        app.state.http_client = upstream

        chat_page = await client.get("/ui/?tab=chat")
        assert chat_page.status_code == 200
        assert 'id="sidebar-new-menu"' in chat_page.text
        assert "New Chat" in chat_page.text
        assert "New Notebook" in chat_page.text
        footer_section = chat_page.text.split('<nav class="sidebar-footer">', 1)[
            1
        ].split("</nav>", 1)[0]
        assert "Notebooks" not in footer_section

        # Create notebook via sidebar action -> OOB sidebar + HX-Push-Url
        created = await client.post("/ui/partials/notebooks/new")
        assert created.status_code == 200
        nbs = await fake_db.list_notebooks()
        assert len(nbs) == 1
        nb = nbs[0]
        assert nb.title == "New Notebook"
        assert (
            created.headers.get("hx-push-url")
            == f"/ui/?tab=notebooks&notebook_id={nb.id}"
        )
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
            NotebookSourceCreateRequest(
                title="Guide", content="Scoped fact.", source_type="text"
            ),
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


async def test_bdd_add_chat_to_notebook_move_switch_new_and_save_as_source(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """User can save a chat transcript as a Notebook source, move chats into/out of Notebooks, and start new Notebook chats."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Project Alpha"))
    conv = await fake_db.create_conversation(title="Deployment Notes", model="qwen-32b")
    await fake_db.add_chat_message(
        conv.id,
        role="user",
        content="What is the rollout threshold?",
        model="qwen-32b",
    )
    await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Canary rollout threshold is 5 percent before full promotion.",
        model="qwen-32b",
    )
    empty_conv = await fake_db.create_conversation(title="Blank Draft")

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        # 1. Chat view renders Notebook dropdown actions for standalone chat
        chat_tab = await client.get(f"/ui/?tab=chat&conversation_id={conv.id}")
        assert chat_tab.status_code == 200
        assert 'id="chat-notebook-menu"' in chat_tab.text
        assert "Move chat to notebook: Project Alpha" in chat_tab.text
        assert "Save chat as source in notebook: Project Alpha" in chat_tab.text

        # 2. Save chat transcript as searchable Notebook Source
        saved_src = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/from-chat/{conv.id}"
        )
        assert saved_src.status_code == 200
        assert 'class="alert alert-success"' in saved_src.text
        assert 'hx-swap-oob="outerHTML"' in saved_src.text
        assert (
            saved_src.headers.get("hx-push-url")
            == f"/ui/?tab=notebooks&notebook_id={nb.id}"
        )
        assert "Chat: Deployment Notes" in saved_src.text
        nb_sources = await fake_db.list_notebook_sources(nb.id)
        assert len(nb_sources) == 1
        assert "Canary rollout threshold is 5 percent" in nb_sources[0].content

        # 3. Move standalone chat into Notebook -> removes from standalone Recent, renders in Notebook chat pane
        attached = await client.post(
            f"/ui/partials/notebooks/{nb.id}/chats/{conv.id}/attach"
        )
        assert attached.status_code == 200
        assert 'class="alert alert-success"' in attached.text
        assert 'hx-swap-oob="outerHTML"' in attached.text
        assert (
            attached.headers.get("hx-push-url")
            == f"/ui/?tab=notebooks&notebook_id={nb.id}&conversation_id={conv.id}"
        )
        assert "Canary rollout threshold is 5 percent" in attached.text
        assert 'id="notebook-chat-select"' not in attached.text
        assert 'id="sidebar-notebook-chats-menu"' in attached.text
        assert "sidebar-notebook-chat-link" in attached.text
        moved_conv = await fake_db.get_conversation(conv.id)
        assert moved_conv is not None and moved_conv.notebook_id == nb.id

        sidebar_after_attach = await client.get("/ui/partials/chat/sidebar")
        assert sidebar_after_attach.status_code == 200
        assert "Deployment Notes" not in sidebar_after_attach.text

        # 4. Create a second + New Chat inside Notebook and switch between them
        new_nb_chat = await client.post(f"/ui/partials/notebooks/{nb.id}/chats/new")
        assert new_nb_chat.status_code == 200
        nb_convs = await fake_db.list_conversations(notebook_id=nb.id)
        assert len(nb_convs) == 2
        created_conv = next(c for c in nb_convs if c.id != conv.id)
        assert (
            new_nb_chat.headers.get("hx-push-url")
            == f"/ui/?tab=notebooks&notebook_id={nb.id}&conversation_id={created_conv.id}"
        )
        assert "Deployment Notes" in new_nb_chat.text

        switched = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb.id}&conversation_id={conv.id}"
        )
        assert switched.status_code == 200
        assert "Canary rollout threshold is 5 percent" in switched.text
        assert (
            switched.headers.get("hx-push-url")
            == f"/ui/?tab=notebooks&notebook_id={nb.id}&conversation_id={conv.id}"
        )

        # 5. Move chat back to standalone Chats
        detached = await client.post(
            f"/ui/partials/notebooks/{nb.id}/chats/{conv.id}/detach"
        )
        assert detached.status_code == 200
        assert 'id="chat-panel"' in detached.text
        assert 'hx-swap-oob="outerHTML"' in detached.text
        assert (
            detached.headers.get("hx-push-url")
            == f"/ui/?tab=chat&conversation_id={conv.id}"
        )
        detached_conv = await fake_db.get_conversation(conv.id)
        assert detached_conv is not None and detached_conv.notebook_id is None

        sidebar_after_detach = await client.get("/ui/partials/chat/sidebar")
        assert "Deployment Notes" in sidebar_after_detach.text

        # 6. Delete chats from Notebook (first with remaining chat, then last chat)
        extra_nb_chat = await client.post(f"/ui/partials/notebooks/{nb.id}/chats/new")
        assert extra_nb_chat.status_code == 200
        nb_convs_before_del = await fake_db.list_conversations(notebook_id=nb.id)
        assert len(nb_convs_before_del) == 2
        del_first, keep_second = nb_convs_before_del[0], nb_convs_before_del[1]

        deleted_first = await client.post(
            f"/ui/partials/notebooks/{nb.id}/chats/{del_first.id}/delete"
        )
        assert deleted_first.status_code == 200
        assert 'class="alert alert-success"' in deleted_first.text
        assert 'hx-swap-oob="outerHTML"' in deleted_first.text
        assert (
            deleted_first.headers.get("hx-push-url")
            == f"/ui/?tab=notebooks&notebook_id={nb.id}&conversation_id={keep_second.id}"
        )
        assert await fake_db.get_conversation(del_first.id) is None

        deleted_last = await client.post(
            f"/ui/partials/notebooks/{nb.id}/chats/{keep_second.id}/delete"
        )
        assert deleted_last.status_code == 200
        assert 'class="alert alert-success"' in deleted_last.text
        assert (
            deleted_last.headers.get("hx-push-url")
            == f"/ui/?tab=notebooks&notebook_id={nb.id}"
        )
        assert await fake_db.get_conversation(keep_second.id) is None
        assert await fake_db.list_conversations(notebook_id=nb.id) == []

        # 7. Expected failure paths render scrubbed error alerts cleanly
        empty_err = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/from-chat/{empty_conv.id}"
        )
        assert empty_err.status_code == 200
        assert 'class="alert alert-error"' in empty_err.text

        missing_attach = await client.post(
            f"/ui/partials/notebooks/{nb.id}/chats/99999/attach"
        )
        assert missing_attach.status_code == 200
        assert 'class="alert alert-error"' in missing_attach.text

        missing_delete = await client.post(
            f"/ui/partials/notebooks/{nb.id}/chats/99999/delete"
        )
        assert missing_delete.status_code == 200
        assert 'class="alert alert-error"' in missing_delete.text

        wrong_nb_delete = await client.post(
            f"/ui/partials/notebooks/{nb.id}/chats/{conv.id}/delete"
        )
        assert wrong_nb_delete.status_code == 200
        assert 'class="alert alert-error"' in wrong_nb_delete.text
        assert await fake_db.get_conversation(conv.id) is not None


async def test_bdd_notebook_auto_smart_index_badge_and_manual_reindex(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Uploading a source in auto mode enqueues background smart indexing and renders status badges."""
    enqueued: list[tuple[int, int]] = []

    async def _fake_nb_enqueue(notebook_id: int, source_id: int) -> int:
        enqueued.append((notebook_id, source_id))
        return len(enqueued)

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Auto Smart NB"))
    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        notebook_index_enqueue_fn=_fake_nb_enqueue,
        mount_ui_app=True,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"HX-Request": "true"},
        ) as client,
    ):
        added = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources",
            data={
                "title": "Auto Doc",
                "document_text": "Paragraph one.\n\nParagraph two.",
            },
        )
        assert added.status_code == 200
        assert "Refining" in added.text
        assert len(enqueued) == 1
        src_id = enqueued[0][1]

        reindexed = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/{src_id}/reindex"
        )
        assert reindexed.status_code == 200
        assert len(enqueued) == 2

        # View source contents and chunks
        viewed = await client.get(f"/ui/partials/notebooks/{nb.id}/sources/{src_id}")
        assert viewed.status_code == 200
        assert 'id="notebook-source-viewer"' in viewed.text
        assert "Paragraph one." in viewed.text
        assert "Chunks (" in viewed.text

        # Edit source title and content via UI partial
        edited = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/{src_id}/edit",
            data={"title": "Edited Auto Doc", "content": "Updated body text for RAG."},
        )
        assert edited.status_code == 200
        assert 'class="alert alert-success"' in edited.text
        assert "Edited Auto Doc" in edited.text
        updated_src = await fake_db.get_notebook_source(nb.id, src_id)
        assert (
            updated_src is not None
            and updated_src.content == "Updated body text for RAG."
        )
        assert len(enqueued) == 3

        # Expected failure: blank edit content renders error alert
        bad_edit = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/{src_id}/edit",
            data={"title": "Edited Auto Doc", "content": "   "},
        )
        assert bad_edit.status_code == 200
        assert 'class="alert alert-error"' in bad_edit.text

        # Expected failure: missing source returns 404
        missing_view = await client.get(f"/ui/partials/notebooks/{nb.id}/sources/99999")
        assert missing_view.status_code == 404

        # Delete source, delete note, and delete notebook buttons require explicit hx-confirm
        sources_panel = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=sources"
        )
        assert sources_panel.status_code == 200
        assert (
            'hx-confirm="Delete notebook Auto Smart NB and all its sources and notes?"'
            in sources_panel.text
        )
        assert (
            'hx-confirm="Delete source Edited Auto Doc and its indexed chunks?"'
            in sources_panel.text
        )

        created_note = await client.post(
            f"/ui/partials/notebooks/{nb.id}/notes",
            data={"title": "Key Finding", "content": "Important note body."},
        )
        assert created_note.status_code == 200
        assert 'hx-confirm="Delete note Key Finding?"' in created_note.text


async def test_bdd_notebooks_ui_full_crud_delete_and_error_paths(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """UI partials cover create, read, rename, source toggle/edit/delete, note delete, notebook delete, and 404/error alerts."""
    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        created = await client.post(
            "/ui/partials/notebooks",
            data={"title": "UI Crud NB", "description": "UI test"},
        )
        assert created.status_code == 200
        assert "Created notebook" in created.text
        notebooks = await fake_db.list_notebooks()
        assert len(notebooks) == 1
        nb_id = notebooks[0].id

        fetched = await client.get(f"/ui/partials/notebooks?notebook_id={nb_id}")
        assert fetched.status_code == 200
        assert "UI Crud NB" in fetched.text

        renamed = await client.post(
            f"/ui/partials/notebooks/{nb_id}/rename",
            data={"title": "Renamed NB"},
        )
        assert renamed.status_code == 200
        assert "Renamed NB" in renamed.text
        nb_after_rename = await fake_db.get_notebook(nb_id)
        assert nb_after_rename is not None and nb_after_rename.title == "Renamed NB"
        assert (
            await client.post(
                "/ui/partials/notebooks/99999/rename", data={"title": "Missing"}
            )
        ).status_code == 404

        added_src = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources",
            data={"title": "UI Source", "document_text": "Line 1.\nLine 2."},
        )
        assert added_src.status_code == 200
        assert "Added source" in added_src.text
        sources = await fake_db.list_notebook_sources(nb_id)
        assert len(sources) == 1
        sid = sources[0].id

        viewed = await client.get(f"/ui/partials/notebooks/{nb_id}/sources/{sid}")
        assert viewed.status_code == 200
        assert "Line 1." in viewed.text

        toggled_off = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources/{sid}/toggle"
        )
        assert toggled_off.status_code == 200
        src_off = await fake_db.get_notebook_source(nb_id, sid)
        assert src_off is not None and src_off.enabled is False

        toggled_on = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources/{sid}/toggle"
        )
        assert toggled_on.status_code == 200
        src_on = await fake_db.get_notebook_source(nb_id, sid)
        assert src_on is not None and src_on.enabled is True

        missing_toggle = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources/99999/toggle"
        )
        assert missing_toggle.status_code == 200
        assert "Source not found." in missing_toggle.text

        edited_src = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources/{sid}/edit",
            data={"title": "UI Source v2", "content": "Updated UI content."},
        )
        assert edited_src.status_code == 200
        assert "Updated source" in edited_src.text

        missing_edit = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources/99999/edit",
            data={"title": "Nope", "content": "Body"},
        )
        assert missing_edit.status_code == 200
        assert "Source not found." in missing_edit.text

        del_src = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources/{sid}/delete"
        )
        assert del_src.status_code == 200
        assert "Removed source." in del_src.text
        assert await fake_db.get_notebook_source(nb_id, sid) is None

        missing_del_src = await client.post(
            f"/ui/partials/notebooks/{nb_id}/sources/{sid}/delete"
        )
        assert missing_del_src.status_code == 200
        assert "Source not found." in missing_del_src.text

        created_note = await client.post(
            f"/ui/partials/notebooks/{nb_id}/notes",
            data={"title": "UI Note", "content": "Important detail."},
        )
        assert created_note.status_code == 200
        notes = await fake_db.list_notebook_notes(nb_id)
        assert len(notes) == 1
        nid = notes[0].id

        notes_view = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb_id}&view=notes"
        )
        assert notes_view.status_code == 200
        assert "Important detail." in notes_view.text

        del_note = await client.post(
            f"/ui/partials/notebooks/{nb_id}/notes/{nid}/delete"
        )
        assert del_note.status_code == 200
        assert "Deleted note." in del_note.text
        assert await fake_db.list_notebook_notes(nb_id) == []

        missing_del_note = await client.post(
            f"/ui/partials/notebooks/{nb_id}/notes/{nid}/delete"
        )
        assert missing_del_note.status_code == 200
        assert "Note not found." in missing_del_note.text

        del_nb = await client.post(f"/ui/partials/notebooks/{nb_id}/delete")
        assert del_nb.status_code == 200
        assert "Deleted notebook." in del_nb.text
        assert await fake_db.get_notebook(nb_id) is None

        events = await fake_db.list_audit_events(limit=20)
        assert any(
            e.action == "notebook.delete" and e.target == str(nb_id) for e in events
        )

        missing_del_nb = await client.post(f"/ui/partials/notebooks/{nb_id}/delete")
        assert missing_del_nb.status_code == 200
        assert "Notebook not found." in missing_del_nb.text


async def test_bdd_save_assistant_message_directly_to_notebook_note(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Notebook chat turns render Copy + Save Note actions that save verbatim replies to Notes."""
    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Direct Save Note NB")
    )
    other_nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Other NB"))
    conv = await fake_db.create_conversation(
        title="Drafting Chat", model="qwen-32b", notebook_id=nb.id
    )
    other_conv = await fake_db.create_conversation(
        title="Other Chat", model="qwen-32b", notebook_id=other_nb.id
    )
    prose = (
        '# Chapter 1 — The Anniversary Night\n\n"I\'m so sorry honey," she whispered.'
    )
    msg = await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content=prose,
        status="completed",
        model="qwen-32b",
        node_name="gpu-1",
    )
    other_msg = await fake_db.add_chat_message(
        other_conv.id,
        role="assistant",
        content="Other notebook content",
        status="completed",
    )

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        chat_view = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=chat&conversation_id={conv.id}"
        )
        assert chat_view.status_code == 200
        assert (
            f"/ui/partials/notebooks/{nb.id}/notes/from-message/{msg.id}"
            in chat_view.text
        )
        assert "Save Note" in chat_view.text
        assert "data-copy-text" in chat_view.text

        saved_resp = await client.post(
            f"/ui/partials/notebooks/{nb.id}/notes/from-message/{msg.id}"
        )
        assert saved_resp.status_code == 200
        assert 'class="alert alert-success"' in saved_resp.text
        assert "Saved message to Notes" in saved_resp.text

        notes = await fake_db.list_notebook_notes(nb.id)
        assert len(notes) == 1
        assert notes[0].title == "Chapter 1 — The Anniversary Night"
        assert notes[0].content == prose

        events = await fake_db.list_audit_events(limit=10)
        assert any(
            e.action == "notebook.note.from_message"
            and e.target == f"{nb.id}:{notes[0].id}"
            for e in events
        )

        # Cross-notebook / missing message IDs render an error cleanly without saving
        cross = await client.post(
            f"/ui/partials/notebooks/{nb.id}/notes/from-message/{other_msg.id}"
        )
        assert cross.status_code == 200
        assert 'class="alert alert-error"' in cross.text
        missing = await client.post(
            f"/ui/partials/notebooks/{nb.id}/notes/from-message/99999"
        )
        assert missing.status_code == 200
        assert 'class="alert alert-error"' in missing.text
        assert len(await fake_db.list_notebook_notes(nb.id)) == 1


@respx.mock
async def test_notebook_right_sidebar_targeted_swaps_and_studio_model_wiring(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Source/note actions swap only #notebook-right-sidebar and Studio reads enabled sources once."""
    await fake_db.upsert_instance(
        "studio-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Targeted Swap NB"))
    conv = await fake_db.create_conversation(
        title="Active Thread", model="qwen-32b", notebook_id=nb.id
    )
    asst_msg = await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Draft takeaway for note",
        model="qwen-32b",
    )

    list_source_calls = 0
    orig_list_sources = fake_db.list_notebook_sources

    async def _counting_list_sources(notebook_id: int):
        nonlocal list_source_calls
        list_source_calls += 1
        return await orig_list_sources(notebook_id)

    fake_db.list_notebook_sources = _counting_list_sources  # type: ignore[method-assign]

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Concise summary [1]."}}]},
        )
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

        panel_r = await client.get(
            f"/ui/partials/notebooks?notebook_id={nb.id}&view=notes"
        )
        assert panel_r.status_code == 200
        assert 'hx-include="#chat_model"' in panel_r.text
        assert 'hx-target="#notebook-right-sidebar"' in panel_r.text

        add_src_r = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources",
            data={"title": "Spec", "document_text": "Grounded content"},
        )
        assert add_src_r.status_code == 200
        assert 'id="notebook-right-sidebar"' in add_src_r.text
        assert 'id="chat-form"' not in add_src_r.text
        assert 'id="chat-messages"' not in add_src_r.text
        assert 'data-right-open="true"' in add_src_r.text
        assert 'data-right-tab="sources"' in add_src_r.text

        src_id = (await orig_list_sources(nb.id))[0].id
        tog_r = await client.post(
            f"/ui/partials/notebooks/{nb.id}/sources/{src_id}/toggle"
        )
        assert tog_r.status_code == 200
        assert 'id="chat-form"' not in tog_r.text
        await client.post(f"/ui/partials/notebooks/{nb.id}/sources/{src_id}/toggle")

        save_msg_note_r = await client.post(
            f"/ui/partials/notebooks/{nb.id}/notes/from-message/{asst_msg.id}"
        )
        assert save_msg_note_r.status_code == 200
        assert 'id="notebook-right-sidebar"' in save_msg_note_r.text
        assert 'data-right-tab="notes"' in save_msg_note_r.text
        assert 'id="chat-form"' not in save_msg_note_r.text

        list_source_calls = 0
        gen_r = await client.post(
            f"/ui/partials/notebooks/{nb.id}/notes/generate",
            data={"note_type": "summary", "model": "qwen-32b"},
        )
        assert gen_r.status_code == 200
        assert 'id="notebook-right-sidebar"' in gen_r.text
        assert 'id="chat-form"' not in gen_r.text
        # One call inside generate_notebook_note_partial (passed into select_notebook_studio_context),
        # plus one inside _render_right_sidebar (never twice before LLM call).
        assert list_source_calls == 2


async def test_notebook_editor_json_and_conflict_safe_save(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """JSON editor endpoints return Monaco metadata/chunks and enforce expected_sha256."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Editor API NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="design.md",
            content="# Heading\n\nInitial body.",
            source_type="markdown",
        ),
    )

    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        missing = await client.get(f"/ui/notebooks/{nb.id}/sources/99999/json")
        assert missing.status_code == 404

        get_r = await client.get(f"/ui/notebooks/{nb.id}/sources/{src.id}/json")
        assert get_r.status_code == 200
        data = get_r.json()
        assert data["id"] == src.id
        assert data["title"] == "design.md"
        assert data["language"] == "markdown"
        assert data["content"] == "# Heading\n\nInitial body."
        assert data["content_sha256"] == src.content_sha256
        assert isinstance(data["chunks"], list)
        assert len(data["chunks"]) >= 1

        # CSRF gate rejects POST without same-origin Origin or HX-Request header
        csrf_r = await client.post(
            f"/ui/notebooks/{nb.id}/sources/{src.id}/save",
            json={"title": "design.md", "content": "# X"},
        )
        assert csrf_r.status_code == 403

        save_r = await client.post(
            f"/ui/notebooks/{nb.id}/sources/{src.id}/save",
            headers={"HX-Request": "true"},
            json={
                "title": "design.md",
                "content": "# Heading\n\nUpdated body.",
                "expected_sha256": src.content_sha256,
            },
        )
        assert save_r.status_code == 200
        saved = save_r.json()
        assert saved["content_changed"] is True
        assert saved["content_sha256"] != src.content_sha256

        # Re-submitting with the old sha256 must return 409 Conflict with current_source
        conflict_r = await client.post(
            f"/ui/notebooks/{nb.id}/sources/{src.id}/save",
            headers={"HX-Request": "true"},
            json={
                "title": "design.md",
                "content": "# Heading\n\nStale overwrite.",
                "expected_sha256": src.content_sha256,
            },
        )
        assert conflict_r.status_code == 409
        conflict_body = conflict_r.json()
        assert (
            conflict_body["current_source"]["content"] == "# Heading\n\nUpdated body."
        )
        assert (
            conflict_body["current_source"]["content_sha256"] == saved["content_sha256"]
        )


async def test_notebook_workbench_layout_has_explorer_editor_splitters_and_active_source(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Notebook panel renders VS Code 3-pane workbench elements, splitters, and active_source_id."""
    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Workbench Layout NB")
    )
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="readme.md",
            content="# Title\nBody",
            source_type="markdown",
        ),
    )

    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        mount_ui_app=True,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        r = await client.get(f"/ui/?tab=notebooks&notebook_id={nb.id}&view=sources")
        assert r.status_code == 200
        html = r.text
        assert 'id="notebook-right-sidebar"' in html
        assert 'id="notebook-editor-pane"' in html
        assert 'id="notebook-editor-tabs"' in html
        assert 'id="monaco-editor-host"' in html
        assert 'id="notebook-splitter-explorer"' in html
        assert 'id="notebook-splitter-chat"' in html
        assert 'role="separator"' in html
        assert 'id="chat_active_source_id"' in html
        assert f'data-open-source="{src.id}"' in html
        assert 'class="notebook-tree-group"' in html
        assert 'id="notebook-editor-hunks-bar"' in html

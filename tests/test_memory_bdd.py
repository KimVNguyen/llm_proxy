"""Phase 6 BDD (Given/When/Then) tests for Memory Collections UI and chat RAG injection."""

import json

import httpx
import respx

from llm_proxy.config import Settings
from llm_proxy.models import (
    InstanceUpsertRequest,
    MemoryCollectionUpsertRequest,
    MemoryEntryUpsertRequest,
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


async def test_bdd_admin_manages_memory_collections_and_entries_in_ui(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given an admin on the Memory tab, creating a collection and entry persists and renders."""
    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with app.router.lifespan_context(app), client:
        tab = await client.get("/ui/?tab=memory")
        assert tab.status_code == 200
        assert "Memory" in tab.text
        assert 'class="alert' not in tab.text

        saved_col = await client.post(
            "/ui/partials/memory/collections",
            data={
                "collection_name": "story-lore",
                "title": "Story Lorebook",
                "description": "World facts",
                "enabled": "on",
            },
        )
        assert saved_col.status_code == 200
        assert "Story Lorebook" in saved_col.text
        assert 'class="alert alert-success"' in saved_col.text

        saved_entry = await client.post(
            "/ui/partials/memory/collections/story-lore/entries",
            data={
                "title": "Iron Keep",
                "content": "Iron Keep stands at the mouth of the Red Gorge.",
                "keywords": "iron keep, red gorge",
            },
        )
        assert saved_entry.status_code == 200
        assert "Iron Keep" in saved_entry.text

        # Expected failure: invalid collection slug shows friendly validation alert
        bad_col = await client.post(
            "/ui/partials/memory/collections",
            data={"collection_name": "bad$slug", "title": "Bad"},
        )
        assert bad_col.status_code == 200
        assert 'class="alert alert-error"' in bad_col.text
        assert "Invalid" in bad_col.text


@respx.mock
async def test_bdd_chat_injects_relevant_memory_and_skips_when_toggled_off(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
) -> None:
    """Given a Memory collection enabled in chat, relevant entries are injected into prompt."""
    await fake_db.upsert_instance(
        "chat-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    await fake_db.upsert_memory_collection(
        "story-lore",
        MemoryCollectionUpsertRequest(title="Story Lorebook", enabled=True),
    )
    await fake_db.upsert_memory_entry(
        "story-lore",
        MemoryEntryUpsertRequest(
            title="Aldervale Charter",
            content="Aldervale is ruled by the Harbor Guild.",
            keywords=["aldervale", "guild"],
        ),
    )
    await fake_db.upsert_memory_entry(
        "story-lore",
        MemoryEntryUpsertRequest(
            title="Desert Oasis",
            content="The Southern Dunes hide an underground spring.",
            keywords=["dunes", "oasis"],
        ),
    )

    llm_calls: list[dict[str, object]] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        llm_calls.append(payload)
        sse = (
            b'data: {"choices":[{"delta":{"content":"Aldervale is ruled by the Harbor Guild."},'
            b'"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(side_effect=llm_handler)

    app, client = _ui_client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    )
    async with httpx.AsyncClient() as upstream, app.router.lifespan_context(app), client:
        app.state.http_client = upstream
        resp = await client.post(
            "/ui/chat/send",
            data={
                "model": "qwen-32b",
                "message": "Who rules Aldervale?",
                "memory_collections": ["story-lore"],
            },
        )
        assert resp.status_code == 200
        assert "Harbor Guild" in resp.text
        prompt_text = json.dumps(llm_calls[0]["messages"])
        assert "Harbor Guild" in prompt_text
        assert "Southern Dunes" not in prompt_text

        # When toggled off, memory is not injected
        llm_calls.clear()
        off_resp = await client.post(
            "/ui/chat/send",
            data={"model": "qwen-32b", "message": "Who rules Aldervale?"},
        )
        assert off_resp.status_code == 200
        off_prompt = json.dumps(llm_calls[0]["messages"])
        assert "Harbor Guild" not in off_prompt

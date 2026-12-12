"""Phase 6 (Slice 6.0) unit tests for Memory Collections, Hybrid RAG, and /api/memory CRUD."""

import httpx
import pytest
import respx
from pydantic import ValidationError

from llm_proxy.config import Settings
from llm_proxy.memory_rag import (
    compute_rrf_score,
    cosine_similarity,
    select_memory_context,
)
from llm_proxy.models import (
    InstanceUpsertRequest,
    MemoryCollectionRecord,
    MemoryCollectionUpsertRequest,
    MemoryEntryRecord,
    MemoryEntryUpsertRequest,
)
from llm_proxy.server import create_app
from tests.conftest import FakeBatchEnqueue, FakeDatabase, FakePowerManager


def _client(
    *,
    settings: Settings,
    db: FakeDatabase,
    pm: FakePowerManager,
    batch_enqueue: FakeBatchEnqueue,
) -> httpx.AsyncClient:
    app = create_app(
        settings=settings,
        db=db,
        power_manager=pm,
        batch_enqueue_fn=batch_enqueue,
        mount_ui_app=False,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_memory_api_requires_bearer_auth(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """/api/memory endpoints enforce constant-time Bearer token authentication."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        assert (await client.get("/api/memory/collections")).status_code == 401
        assert (
            await client.get("/api/memory/collections", headers={"Authorization": "Bearer wrong"})
        ).status_code == 401
        assert (
            await client.put(
                "/api/memory/collections/project-plan",
                json={"title": "Project Plan", "description": "Roadmap"},
            )
        ).status_code == 401
        assert (await client.delete("/api/memory/collections/project-plan")).status_code == 401

        ok = await client.get("/api/memory/collections", headers=auth_headers)
        assert ok.status_code == 200
        assert ok.json() == []


async def test_memory_collection_and_entry_crud_with_failure_paths(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """CRUD for Memory Collections and Entries validates slugs, bounds, 404s, and audits."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        created = await client.put(
            "/api/memory/collections/story-lore",
            headers=auth_headers,
            json={"title": "Story Lorebook", "description": "World building", "enabled": True},
        )
        assert created.status_code == 200
        assert created.json()["collection_name"] == "story-lore"

        entry = await client.post(
            "/api/memory/collections/story-lore/entries",
            headers=auth_headers,
            json={
                "title": "Aldervale",
                "content": "Aldervale is a northern harbor city guarded by stone lighthouses.",
                "keywords": ["aldervale", "harbor"],
                "always_include": False,
            },
        )
        assert entry.status_code == 200
        entry_id = entry.json()["id"]
        assert entry.json()["keywords"] == ["aldervale", "harbor"]

        listed = await client.get(
            "/api/memory/collections/story-lore/entries",
            headers=auth_headers,
        )
        assert listed.status_code == 200
        assert len(listed.json()) == 1

        # Expected failure: invalid collection slug
        bad_slug = await client.put(
            "/api/memory/collections/bad$slug",
            headers=auth_headers,
            json={"title": "Bad"},
        )
        assert bad_slug.status_code == 400

        # Expected failure: missing collection on entry create -> 404
        missing_col = await client.post(
            "/api/memory/collections/nonexistent/entries",
            headers=auth_headers,
            json={"title": "Test", "content": "Hello"},
        )
        assert missing_col.status_code == 404

        # Expected failure: empty content -> 422
        empty_content = await client.post(
            "/api/memory/collections/story-lore/entries",
            headers=auth_headers,
            json={"title": "Empty", "content": "   "},
        )
        assert empty_content.status_code == 422

        deleted_entry = await client.delete(
            f"/api/memory/collections/story-lore/entries/{entry_id}",
            headers=auth_headers,
        )
        assert deleted_entry.status_code == 204
        assert (
            await client.delete(
                f"/api/memory/collections/story-lore/entries/{entry_id}",
                headers=auth_headers,
            )
        ).status_code == 404

        deleted_col = await client.delete(
            "/api/memory/collections/story-lore",
            headers=auth_headers,
        )
        assert deleted_col.status_code == 204
        assert (
            await client.delete("/api/memory/collections/story-lore", headers=auth_headers)
        ).status_code == 404

        events = await fake_db.list_audit_events(limit=10)
        assert any(e.action == "memory.collection.upsert" for e in events)
        assert any(e.action == "memory.collection.delete" for e in events)


def test_rrf_and_cosine_helpers_and_validation() -> None:
    """RRF scoring, cosine similarity, and Pydantic bounds behave deterministically."""
    assert compute_rrf_score([1, None], k=60) > compute_rrf_score([5, None], k=60)
    assert compute_rrf_score([1, 1], k=60) > compute_rrf_score([1, None], k=60)
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([], []) == 0.0

    with pytest.raises(ValidationError):
        MemoryCollectionUpsertRequest(title="")
    with pytest.raises(ValidationError):
        MemoryEntryUpsertRequest(title="Valid", content="")


@respx.mock
async def test_hybrid_rag_selects_relevant_entries_and_degrades_when_embeddings_fail(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """Hybrid retrieval injects always_include + top matches and falls back if embeddings fail."""
    col = await fake_db.upsert_memory_collection(
        "project-plan",
        MemoryCollectionUpsertRequest(title="Project Plan", enabled=True),
    )
    assert isinstance(col, MemoryCollectionRecord)

    e_always = await fake_db.upsert_memory_entry(
        "project-plan",
        MemoryEntryUpsertRequest(
            title="Core Rule",
            content="Always use parameterized SQL queries.",
            always_include=True,
        ),
    )
    e_relevant = await fake_db.upsert_memory_entry(
        "project-plan",
        MemoryEntryUpsertRequest(
            title="Wake-on-LAN Spec",
            content="GPU nodes wake via UDP port 9 magic packets and SSH poweroff gate.",
            keywords=["wol", "magic packet"],
        ),
    )
    await fake_db.upsert_memory_entry(
        "project-plan",
        MemoryEntryUpsertRequest(
            title="Unrelated Recipe",
            content="Bake sourdough bread at 450F for 20 minutes.",
            keywords=["sourdough"],
        ),
    )
    assert isinstance(e_always, MemoryEntryRecord)

    selected = await select_memory_context(
        db=fake_db,
        collection_names=["project-plan"],
        query="How does the Wake-on-LAN magic packet work?",
        settings=test_settings,
        http_client=None,
    )
    titles = [m.title for m in selected]
    assert "Core Rule" in titles
    assert "Wake-on-LAN Spec" in titles
    assert "Unrelated Recipe" not in titles
    assert e_relevant.id in [m.id for m in selected]


@respx.mock
async def test_hybrid_rag_uses_embeddings_and_degrades_on_embedding_500(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """Semantic /v1/embeddings matches zero-keyword entries and degrades cleanly on HTTP 500."""
    await fake_db.upsert_instance(
        "embed-inst",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="bge-m3",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    await fake_db.upsert_memory_collection(
        "lore",
        MemoryCollectionUpsertRequest(title="Lore", enabled=True),
    )
    sem_entry = await fake_db.upsert_memory_entry(
        "lore",
        MemoryEntryUpsertRequest(
            title="Ancient Treaty",
            content="Signed beneath the silver moon.",
            keywords=[],
        ),
    )
    await fake_db.set_memory_entry_embedding(sem_entry.id, [1.0, 0.0, 0.0])

    embed_settings = test_settings.model_copy(update={"memory_embedding_model": "bge-m3"})
    respx.post("http://192.168.1.150:8000/v1/embeddings").mock(
        return_value=httpx.Response(200, json={"data": [{"embedding": [1.0, 0.0, 0.0]}]})
    )

    async with httpx.AsyncClient() as client:
        selected = await select_memory_context(
            db=fake_db,
            collection_names=["lore"],
            query="completely different phrasing",
            settings=embed_settings,
            http_client=client,
        )
        assert [m.id for m in selected] == [sem_entry.id]

    # Expected failure: /v1/embeddings returns 500 -> graceful fallback without raising
    respx.post("http://192.168.1.150:8000/v1/embeddings").mock(
        return_value=httpx.Response(500, json={"error": "embed down"})
    )
    async with httpx.AsyncClient() as client:
        fallback = await select_memory_context(
            db=fake_db,
            collection_names=["lore"],
            query="silver moon",
            settings=embed_settings,
            http_client=client,
        )
        assert [m.id for m in fallback] == [sem_entry.id]

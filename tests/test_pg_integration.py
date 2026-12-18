"""Real PostgreSQL + pgvector integration tests (executed when TEST_DATABASE_URL is set)."""

import os
from uuid import uuid4

import pytest

from llm_proxy.crypto import SecretBox
from llm_proxy.db import Database
from llm_proxy.models import (
    InstanceUpsertRequest,
    McpServerUpsertRequest,
    NodeUpsertRequest,
    NotebookChunkInput,
    NotebookNoteCreateRequest,
    NotebookSourceCreateRequest,
    NotebookUpsertRequest,
)
from llm_proxy.worker import create_procrastinate_app, ensure_procrastinate_schema

pytestmark = pytest.mark.integration


def _test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip(
            "TEST_DATABASE_URL not set; skipping real PostgreSQL integration test"
        )
    return url


async def test_postgres_migrations_crud_pgvector_tsvector_and_procrastinate() -> None:
    """Verify idempotent migrations, encryption, pgvector, tsvector, and Procrastinate schema."""
    db_url = _test_db_url()
    secret_box = SecretBox("integration-test-secret-key-32-bytes!!")
    db = Database(db_url, secret_box=secret_box)
    suffix = uuid4().hex[:8]
    node_name = f"int-node-{suffix}"
    inst_name = f"int-inst-{suffix}"
    mcp_name = f"int-mcp-{suffix}"
    nb_id: int | None = None
    conv_id: int | None = None

    await db.open()
    try:
        assert await db.check_health() is True
        # Migrations must be idempotent across repeated runs
        await db.run_migrations()
        await db.run_migrations()
        proc_app = create_procrastinate_app(db_url)
        async with proc_app.open_async():
            await ensure_procrastinate_schema(proc_app, db)

        await db.upsert_node(
            node_name,
            NodeUpsertRequest(
                host="192.168.1.200",
                llm_base_url="http://192.168.1.200:8000",
            ),
            "02:00:00:00:00:01",
        )
        await db.upsert_instance(
            inst_name,
            InstanceUpsertRequest(
                node_name=node_name,
                model_name="qwen-32b",
                llm_base_url="http://192.168.1.200:8000",
                api_key="inst-secret-123",
            ),
        )
        assert await db.get_instance_api_key(inst_name) == "inst-secret-123"

        lease = await db.acquire_lease(node_name, "integration-test", ttl_seconds=30)
        assert await db.count_active_leases(node_name) == 1
        await db.release_lease(lease.lease_id)
        assert await db.count_active_leases(node_name) == 0

        await db.upsert_mcp_server(
            mcp_name,
            McpServerUpsertRequest(
                transport="streamable_http",
                base_url="http://192.168.1.50:8080/mcp",
                api_key="mcp-secret-456",
            ),
        )
        assert await db.get_mcp_server_api_key(mcp_name) == "mcp-secret-456"
        await db.set_mcp_server_tools(
            mcp_name, [{"name": "get_metrics", "description": "Metrics"}]
        )

        nb = await db.create_notebook(
            NotebookUpsertRequest(title=f"Integration NB {suffix}")
        )
        nb_id = nb.id
        src = await db.add_notebook_source(
            nb.id,
            NotebookSourceCreateRequest(
                title="Harbor Charter",
                content="Aldervale harbor is guarded by twin stone lighthouses.",
                source_type="markdown",
            ),
        )
        chunks = await db.list_notebook_chunks(nb.id, source_id=src.id)
        await db.set_notebook_chunk_embedding(chunks[0].id, [0.1, 0.2, 0.3])
        vec_hits = await db.search_notebook_chunks_vector(
            nb.id, [0.1, 0.2, 0.3], limit=5
        )
        assert len(vec_hits) == 1
        assert vec_hits[0][0].id == chunks[0].id
        assert vec_hits[0][1] > 0.99
        hits = await db.search_notebook_chunks_lexical(nb.id, "stone lighthouses")
        assert len(hits) == 1
        assert hits[0][0].source_id == src.id

        # Slice 1: metadata, dedup, atomic chunk replacement, and context_summary GIN search
        assert src.content_sha256
        assert src.token_count > 0
        dup_src = await db.add_notebook_source(
            nb.id,
            NotebookSourceCreateRequest(
                title="Harbor Charter Dup",
                content="Aldervale harbor is guarded by twin stone lighthouses.",
                source_type="markdown",
            ),
        )
        assert dup_src.id == src.id
        replaced_chunks = await db.replace_notebook_chunks(
            nb.id,
            src.id,
            [
                NotebookChunkInput(
                    title="Harbor Defense",
                    content="Aldervale harbor is guarded by twin stone lighthouses.",
                    context_summary="Maritime beacon navigation protocol.",
                    heading_path="Harbor > Beacons",
                    token_count=10,
                    start_char=0,
                    end_char=54,
                )
            ],
            chunking_mode="llm_logical",
            indexing_status="ready_smart",
        )
        assert len(replaced_chunks) == 1
        assert replaced_chunks[0].heading_path == "Harbor > Beacons"
        ctx_hits = await db.search_notebook_chunks_lexical(nb.id, "maritime beacon")
        assert len(ctx_hits) == 1
        assert ctx_hits[0][0].id == replaced_chunks[0].id

        edited_src = await db.update_notebook_source(
            nb.id,
            src.id,
            title="Harbor Charter v2",
            content="Harbor beacons now use solar relays.",
        )
        assert edited_src is not None
        assert edited_src.title == "Harbor Charter v2"
        assert edited_src.content_sha256 != src.content_sha256
        v2_hits = await db.search_notebook_chunks_lexical(nb.id, "solar relays")
        assert len(v2_hits) == 1

        note = await db.add_notebook_note(
            nb.id,
            NotebookNoteCreateRequest(
                title="Summary", content="Lighthouses guard Aldervale."
            ),
        )
        assert note.notebook_id == nb.id

        conv = await db.create_conversation(title=f"Int Chat {suffix}")
        conv_id = conv.id
        standalone = await db.list_conversations(standalone_only=True)
        assert any(c.id == conv.id for c in standalone)

        moved = await db.set_conversation_notebook(conv.id, nb.id)
        assert moved is not None and moved.notebook_id == nb.id
        nb_convs = await db.list_conversations(notebook_id=nb.id)
        assert [c.id for c in nb_convs] == [conv.id]
        standalone_after_move = await db.list_conversations(standalone_only=True)
        assert all(c.id != conv.id for c in standalone_after_move)

        detached = await db.set_conversation_notebook(conv.id, None)
        assert detached is not None and detached.notebook_id is None
        assert any(
            c.id == conv.id for c in await db.list_conversations(standalone_only=True)
        )

        # Re-attach then delete notebook -> conversation must safely detach (not orphan)
        reattached = await db.set_conversation_notebook(conv.id, nb.id)
        assert reattached is not None and reattached.notebook_id == nb.id
        deleted_nb = await db.delete_notebook(nb.id)
        assert deleted_nb is True
        nb_id = None
        after_nb_delete = await db.get_conversation(conv.id)
        assert after_nb_delete is not None and after_nb_delete.notebook_id is None
    finally:
        if nb_id is not None:
            await db.delete_notebook(nb_id)
        if conv_id is not None:
            await db.delete_conversation(conv_id)
        await db.delete_mcp_server(mcp_name)
        await db.delete_instance(inst_name)
        await db.delete_node(node_name)
        await db.close()

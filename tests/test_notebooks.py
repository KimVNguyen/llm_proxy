"""Phase 6 (Notebooks) unit & API tests for Notebooks, Sources (MD/TXT/PDF), Chunks, Notes, and RAG."""

import io
import json

import httpx
import pytest
import respx
from pydantic import ValidationError
from pypdf import PdfWriter

from llm_proxy.config import Settings
from llm_proxy.models import (
    InstanceUpsertRequest,
    NotebookChunkInput,
    NotebookChunkRecord,
    NotebookNoteCreateRequest,
    NotebookSourceCreateRequest,
    NotebookSourceNotFoundError,
    NotebookUpsertRequest,
)
from llm_proxy.notebooks_rag import (
    build_structural_chunks,
    chunk_document_text,
    compute_rrf_score,
    cosine_similarity,
    extract_text_from_upload,
    format_notebook_prompt_block,
    index_notebook_source_job,
    llm_logical_chunk_blocks,
    parse_atomic_blocks,
    select_notebook_context,
    select_notebook_prompt_context,
    select_notebook_studio_context,
)
from llm_proxy.server import create_app
from llm_proxy.ui.chat_service import format_conversation_markdown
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
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _make_blank_pdf_bytes() -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(buf)
    return buf.getvalue()


async def test_notebooks_api_requires_bearer_auth(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """/api/notebooks endpoints enforce constant-time Bearer token authentication."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        assert (await client.get("/api/notebooks")).status_code == 401
        assert (
            await client.get(
                "/api/notebooks", headers={"Authorization": "Bearer wrong"}
            )
        ).status_code == 401
        assert (
            await client.post("/api/notebooks", json={"title": "Test Notebook"})
        ).status_code == 401
        assert (await client.delete("/api/notebooks/1")).status_code == 401

        ok = await client.get("/api/notebooks", headers=auth_headers)
        assert ok.status_code == 200
        assert ok.json() == []


async def test_notebooks_sources_notes_crud_and_failure_paths(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """CRUD for Notebooks, Sources (toggle/upload), and Notes validates bounds, 404s, and audits."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        created = await client.post(
            "/api/notebooks",
            headers=auth_headers,
            json={"title": "Cluster Architecture", "description": "Infra & specs"},
        )
        assert created.status_code == 200
        nb_id = created.json()["id"]
        assert created.json()["title"] == "Cluster Architecture"

        # Upload Markdown source -> auto-chunked
        src = await client.post(
            f"/api/notebooks/{nb_id}/sources/upload",
            headers=auth_headers,
            files={
                "file": (
                    "spec.md",
                    b"# Power\nWoL UDP port 9.\n\n# Auth\nBearer token.",
                    "text/markdown",
                )
            },
        )
        assert src.status_code == 200
        src_id = src.json()["id"]
        assert src.json()["chunk_count"] == 2
        assert src.json()["enabled"] is True

        # Toggle source off
        toggled = await client.patch(
            f"/api/notebooks/{nb_id}/sources/{src_id}",
            headers=auth_headers,
            json={"enabled": False},
        )
        assert toggled.status_code == 200
        assert toggled.json()["enabled"] is False

        # Modify source title and content -> re-chunks and updates SHA-256
        edited = await client.patch(
            f"/api/notebooks/{nb_id}/sources/{src_id}",
            headers=auth_headers,
            json={
                "title": "Updated Spec",
                "content": "# Revised\nNew token rotation rules.",
            },
        )
        assert edited.status_code == 200
        assert edited.json()["title"] == "Updated Spec"
        assert "New token rotation rules." in edited.json()["content"]
        assert edited.json()["chunk_count"] == 1
        assert edited.json()["content_sha256"] != src.json()["content_sha256"]

        # Expected failure: empty content on update -> 422
        bad_edit = await client.patch(
            f"/api/notebooks/{nb_id}/sources/{src_id}",
            headers=auth_headers,
            json={"content": "   "},
        )
        assert bad_edit.status_code == 422

        # Pin a note
        note = await client.post(
            f"/api/notebooks/{nb_id}/notes",
            headers=auth_headers,
            json={
                "title": "Key Finding",
                "content": "WoL uses UDP port 9.",
                "note_type": "note",
            },
        )
        assert note.status_code == 200
        note_id = note.json()["id"]

        # Expected failure: unsupported file extension -> 422
        bad_file = await client.post(
            f"/api/notebooks/{nb_id}/sources/upload",
            headers=auth_headers,
            files={"file": ("bad.exe", b"MZ", "application/octet-stream")},
        )
        assert bad_file.status_code == 422

        # Expected failure: blank PDF (no extractable text) -> 422
        blank_pdf = await client.post(
            f"/api/notebooks/{nb_id}/sources/upload",
            headers=auth_headers,
            files={"file": ("empty.pdf", _make_blank_pdf_bytes(), "application/pdf")},
        )
        assert blank_pdf.status_code == 422

        # Expected failure: missing notebook -> 404
        assert (
            await client.get("/api/notebooks/99999", headers=auth_headers)
        ).status_code == 404

        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/notes/{note_id}", headers=auth_headers
            )
        ).status_code == 204
        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/sources/{src_id}", headers=auth_headers
            )
        ).status_code == 204
        assert (
            await client.delete(f"/api/notebooks/{nb_id}", headers=auth_headers)
        ).status_code == 204
        assert (
            await client.delete(f"/api/notebooks/{nb_id}", headers=auth_headers)
        ).status_code == 404

        events = await fake_db.list_audit_events(limit=10)
        assert any(e.action == "notebook.upsert" for e in events)
        assert any(e.action == "notebook.delete" for e in events)


def test_chunking_rrf_and_validation() -> None:
    """Chunker, RRF, cosine similarity, and Pydantic validation work deterministically."""
    assert compute_rrf_score([1, None], k=60) > compute_rrf_score([5, None], k=60)
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([], []) == 0.0

    chunks = chunk_document_text("Doc", "# A\nAlpha.\n\n# B\nBeta.")
    assert len(chunks) == 2

    with pytest.raises(ValueError, match="supported"):
        extract_text_from_upload(b"data", filename="bad.bin")
    with pytest.raises(ValueError, match="filename"):
        extract_text_from_upload(b"hello", filename="../etc/passwd.txt")
    with pytest.raises(ValueError, match="Executable"):
        extract_text_from_upload(b"MZ\x90\x00", filename="spoofed.txt")
    with pytest.raises(ValueError, match="Executable"):
        extract_text_from_upload(b"\x7fELF\x02", filename="spoofed.md")
    with pytest.raises(ValueError, match="PDF header"):
        extract_text_from_upload(b"not a pdf", filename="fake.pdf")
    with pytest.raises(ValueError, match="active content"):
        extract_text_from_upload(
            b"%PDF-1.4\n1 0 obj\n<< /JavaScript (alert(1)) >>\n%%EOF",
            filename="evil.pdf",
        )
    with pytest.raises(ValueError, match="binary or control"):
        extract_text_from_upload(b"hello\x00world", filename="null.txt")
    with pytest.raises(ValidationError):
        NotebookUpsertRequest(title="")
    with pytest.raises(ValidationError):
        NotebookSourceCreateRequest(title="Valid", content="   ")
    with pytest.raises(ValidationError):
        NotebookNoteCreateRequest(title="", content="Body")


@respx.mock
async def test_notebook_rag_respects_per_source_toggle_and_embeddings_fallback(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """RAG searches only enabled sources in the notebook and falls back if embeddings 500."""
    await fake_db.upsert_instance(
        "embed-inst",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="bge-m3",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Research"))
    s1 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Harbor Spec",
            content="Aldervale harbor is guarded by twin stone lighthouses.",
            source_type="markdown",
        ),
    )
    s2 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Disabled Draft",
            content="Secret disabled lighthouse note.",
            source_type="text",
            enabled=False,
        ),
    )
    assert s2.enabled is False

    chunks_s1 = await fake_db.list_notebook_chunks(nb.id, source_id=s1.id)
    await fake_db.set_notebook_chunk_embedding(chunks_s1[0].id, [1.0, 0.0])

    embed_settings = test_settings.model_copy(
        update={"memory_embedding_model": "bge-m3"}
    )
    respx.post("http://192.168.1.150:8000/v1/embeddings").mock(
        return_value=httpx.Response(500, json={"error": "down"})
    )
    async with httpx.AsyncClient() as client:
        hits = await select_notebook_context(
            db=fake_db,
            notebook_id=nb.id,
            query="stone lighthouses",
            settings=embed_settings,
            http_client=client,
        )
    assert len(hits) == 1
    assert hits[0].source_id == s1.id
    prompt, meta = format_notebook_prompt_block(hits)
    assert "[1]" in prompt
    assert meta[0]["title"] == hits[0].title


async def test_format_conversation_markdown(fake_db: FakeDatabase) -> None:
    """format_conversation_markdown formats metadata, roles, and optional reasoning."""
    conv = await fake_db.create_conversation(
        title="Arch Sync",
        model="qwen-32b",
        system_prompt="Be brief.",
        temperature=0.3,
    )
    await fake_db.add_chat_message(
        conv.id, role="user", content="How does WoL work?", model="qwen-32b"
    )
    await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Via UDP port 9.",
        reasoning="Check config defaults",
        model="qwen-32b",
    )
    msgs = await fake_db.list_chat_messages(conv.id)

    with_reasoning = format_conversation_markdown(conv, msgs, include_reasoning=True)
    assert "# Arch Sync" in with_reasoning
    assert "- **Model:** `qwen-32b`" in with_reasoning
    assert "Be brief." in with_reasoning
    assert "## User" in with_reasoning
    assert "## Assistant (qwen-32b)" in with_reasoning
    assert "<summary>Reasoning</summary>" in with_reasoning
    assert "Check config defaults" in with_reasoning

    without_reasoning = format_conversation_markdown(
        conv, msgs, include_reasoning=False
    )
    assert "Via UDP port 9." in without_reasoning
    assert "<summary>Reasoning</summary>" not in without_reasoning
    assert "Check config defaults" not in without_reasoning


async def test_notebook_chat_assign_detach_and_save_as_source_api(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """API supports saving a chat as a source, moving/detaching chats, and detaching on notebook delete."""
    conv = await fake_db.create_conversation(title="WoL Spec Chat", model="qwen-32b")
    await fake_db.add_chat_message(
        conv.id, role="user", content="How are nodes woken?", model="qwen-32b"
    )
    await fake_db.add_chat_message(
        conv.id,
        role="assistant",
        content="Wake-on-LAN sends magic packets on UDP port 9.",
        model="qwen-32b",
    )
    empty_conv = await fake_db.create_conversation(title="Empty Chat")

    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        nb_resp = await client.post(
            "/api/notebooks",
            headers=auth_headers,
            json={"title": "Infra Research"},
        )
        assert nb_resp.status_code == 200
        nb_id = nb_resp.json()["id"]

        # Auth checks
        assert (
            await client.post(f"/api/notebooks/{nb_id}/chats/{conv.id}")
        ).status_code == 401
        assert (
            await client.delete(f"/api/notebooks/{nb_id}/chats/{conv.id}")
        ).status_code == 401
        assert (
            await client.post(f"/api/notebooks/{nb_id}/sources/from-chat/{conv.id}")
        ).status_code == 401

        # Save chat transcript as searchable Markdown source
        src_resp = await client.post(
            f"/api/notebooks/{nb_id}/sources/from-chat/{conv.id}",
            headers=auth_headers,
        )
        assert src_resp.status_code == 200
        src_json = src_resp.json()
        assert src_json["source_type"] == "markdown"
        assert src_json["enabled"] is True
        assert src_json["chunk_count"] >= 1
        assert "WoL Spec Chat" in src_json["title"]

        hits = await select_notebook_context(
            db=fake_db,
            notebook_id=nb_id,
            query="magic packets UDP",
            settings=test_settings,
        )
        assert len(hits) >= 1
        assert any("magic packets" in h.content for h in hits)

        # Expected failures for save-as-source
        assert (
            await client.post(
                f"/api/notebooks/{nb_id}/sources/from-chat/{empty_conv.id}",
                headers=auth_headers,
            )
        ).status_code == 422
        assert (
            await client.post(
                f"/api/notebooks/99999/sources/from-chat/{conv.id}",
                headers=auth_headers,
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/api/notebooks/{nb_id}/sources/from-chat/99999",
                headers=auth_headers,
            )
        ).status_code == 404

        # Move/assign chat into notebook
        assign_resp = await client.post(
            f"/api/notebooks/{nb_id}/chats/{conv.id}",
            headers=auth_headers,
        )
        assert assign_resp.status_code == 200
        assert assign_resp.json()["notebook_id"] == nb_id
        assert [c.id for c in await fake_db.list_conversations(notebook_id=nb_id)] == [
            conv.id
        ]
        assert conv.id not in [
            c.id for c in await fake_db.list_conversations(standalone_only=True)
        ]

        # Expected failures for assign
        assert (
            await client.post(
                f"/api/notebooks/99999/chats/{conv.id}", headers=auth_headers
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/api/notebooks/{nb_id}/chats/99999", headers=auth_headers
            )
        ).status_code == 404

        # Detach chat back to standalone
        detach_resp = await client.delete(
            f"/api/notebooks/{nb_id}/chats/{conv.id}",
            headers=auth_headers,
        )
        assert detach_resp.status_code == 200
        assert detach_resp.json()["notebook_id"] is None
        assert conv.id in [
            c.id for c in await fake_db.list_conversations(standalone_only=True)
        ]

        # Expected failures for detach
        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/chats/{conv.id}", headers=auth_headers
            )
        ).status_code == 404
        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/chats/99999", headers=auth_headers
            )
        ).status_code == 404

        # Safe notebook deletion detaches linked chats instead of orphaning them
        reassigned = await client.post(
            f"/api/notebooks/{nb_id}/chats/{conv.id}",
            headers=auth_headers,
        )
        assert reassigned.status_code == 200
        assert (
            await client.delete(f"/api/notebooks/{nb_id}", headers=auth_headers)
        ).status_code == 204
        after_nb_del = await fake_db.get_conversation(conv.id)
        assert after_nb_del is not None and after_nb_del.notebook_id is None

        events = await fake_db.list_audit_events(limit=20)
        actions = {e.action for e in events}
        assert "notebook.source.from_chat" in actions
        assert "notebook.chat.assign" in actions
        assert "notebook.chat.detach" in actions


async def test_notebook_source_dedup_and_atomic_chunk_replacement(
    fake_db: FakeDatabase,
    test_settings: Settings,
) -> None:
    """Duplicate uploads deduplicate by SHA-256, re-saved chats update in-place, and chunk swaps are atomic."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Storage Spec"))

    s1 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Design Doc",
            content="Wake-on-LAN uses UDP port 9.",
            source_type="markdown",
        ),
    )
    assert s1.content_sha256
    assert s1.token_count > 0
    assert s1.chunking_mode == "structural"
    assert s1.indexing_status == "ready_fast"

    # Re-adding identical content deduplicates instead of creating a second row
    s1_dup = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Design Doc Copy",
            content="Wake-on-LAN uses UDP port 9.",
            source_type="markdown",
        ),
    )
    assert s1_dup.id == s1.id
    assert len(await fake_db.list_notebook_sources(nb.id)) == 1

    # Re-saving the same origin_conversation_id updates the existing source in place
    c1 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Chat: Spec",
            content="Initial turn content.",
            source_type="markdown",
            origin_conversation_id=42,
        ),
    )
    c2 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Chat: Spec Updated",
            content="Initial turn content.\n\nFollow-up answer.",
            source_type="markdown",
            origin_conversation_id=42,
        ),
    )
    assert c2.id == c1.id
    assert c2.title == "Chat: Spec Updated"
    assert "Follow-up answer." in c2.content

    # Atomic chunk replacement updates metadata and supports context_summary search
    replaced = await fake_db.replace_notebook_chunks(
        nb.id,
        s1.id,
        [
            NotebookChunkInput(
                title="WoL Flow",
                content="Magic packets target the node MAC address.",
                context_summary="Explains Wake-on-LAN magic packet routing.",
                heading_path="Power > WoL",
                token_count=9,
                start_char=0,
                end_char=42,
            )
        ],
        chunking_mode="llm_logical",
        indexing_status="ready_smart",
    )
    assert len(replaced) == 1
    assert replaced[0].context_summary == "Explains Wake-on-LAN magic packet routing."
    assert replaced[0].heading_path == "Power > WoL"
    refreshed_src = await fake_db.get_notebook_source(nb.id, s1.id)
    assert refreshed_src is not None
    assert refreshed_src.chunking_mode == "llm_logical"
    assert refreshed_src.indexing_status == "ready_smart"

    hits = await select_notebook_context(
        db=fake_db,
        notebook_id=nb.id,
        query="routing",
        settings=test_settings,
    )
    assert any(h.id == replaced[0].id for h in hits)

    with pytest.raises(NotebookSourceNotFoundError):
        await fake_db.replace_notebook_chunks(
            nb.id,
            99999,
            [],
            chunking_mode="llm_logical",
            indexing_status="ready_smart",
        )


def test_structural_chunking_preserves_code_tables_chat_turns_and_offsets() -> None:
    """Structural chunker keeps code blocks, tables, and Q&A pairs intact with valid offsets."""
    code_block = (
        "```python\n" + "\n".join(f"x_{i} = {i} * 2" for i in range(60)) + "\n```"
    )
    table_block = "| Key | Value |\n|---|---|\n" + "\n".join(
        f"| k{i} | v{i}_long_description_value |" for i in range(30)
    )
    doc = (
        "# System\n\n"
        "Intro paragraph explaining the proxy.\n\n"
        "## Config\n\n"
        f"{code_block}\n\n"
        f"{table_block}\n\n"
        "Closing remarks."
    )
    blocks = parse_atomic_blocks(doc)
    assert any(code_block in b.text for b in blocks)
    assert any(table_block in b.text for b in blocks)

    chunks = build_structural_chunks("Spec", doc, target_tokens=200, max_tokens=500)
    assert len(chunks) >= 2
    assert any(code_block in c.content for c in chunks), (
        "Fenced code block must not be split"
    )
    assert any(table_block in c.content for c in chunks), (
        "Markdown table must not be split"
    )
    assert any("System > Config" in c.heading_path for c in chunks)
    for c in chunks:
        assert 0 <= c.start_char < c.end_char <= len(doc)
        assert c.token_count > 0

    chat_md = (
        "# Debug Chat\n\n"
        "## User\n\nWhy did node-1 fail health check?\n\n"
        "## Assistant (qwen-32b)\n\nBecause port 8000 timed out after 10s.\n\n"
        "## User\n\nHow do I increase it?\n\n"
        "## Assistant (qwen-32b)\n\nSet BOOT_TIMEOUT_SECONDS=180 in .env."
    )
    chat_chunks = build_structural_chunks(
        "Chat: Debug", chat_md, target_tokens=80, max_tokens=200
    )
    assert any(
        "Why did node-1 fail health check?" in c.content
        and "Because port 8000 timed out after 10s." in c.content
        for c in chat_chunks
    )


@respx.mock
async def test_llm_logical_chunk_blocks_validates_repairs_and_falls_back() -> None:
    """Index-only LLM chunker repairs skipped blocks, preserves verbatim text, and falls back on 500."""
    import json

    doc = (
        "Block one introduces Wake-on-LAN.\n\n"
        "Block two describes UDP port 9.\n\n"
        "Block three was omitted by the model.\n\n"
        "Block four explains Bearer authentication."
    )
    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                [
                                    {
                                        "start": 1,
                                        "end": 2,
                                        "title": "Wake-on-LAN",
                                        "summary": "Covers UDP port 9 magic packets.",
                                    },
                                    {
                                        "start": 4,
                                        "end": 4,
                                        "title": "Bearer Auth",
                                        "summary": "Covers API token verification.",
                                    },
                                ]
                            )
                        }
                    }
                ]
            },
        )
    )
    async with httpx.AsyncClient() as client:
        chunks = await llm_logical_chunk_blocks(
            "Spec",
            doc,
            client=client,
            target_url="http://192.168.1.150:8000/v1/chat/completions",
            headers={"Content-Type": "application/json"},
            upstream_model="qwen-32b",
        )
    assert chunks is not None
    joined = "\n\n".join(c.content for c in chunks)
    assert "Block one introduces Wake-on-LAN." in joined
    assert "Block three was omitted by the model." in joined
    assert "Block four explains Bearer authentication." in joined
    assert chunks[0].context_summary == "Covers UDP port 9 magic packets."

    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(500, json={"error": "upstream down"})
    )
    async with httpx.AsyncClient() as client:
        failed = await llm_logical_chunk_blocks(
            "Spec",
            doc,
            client=client,
            target_url="http://192.168.1.150:8000/v1/chat/completions",
            headers={"Content-Type": "application/json"},
            upstream_model="qwen-32b",
        )
    assert failed is None


@respx.mock
async def test_index_notebook_source_job_auto_wakes_and_embeds(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
) -> None:
    """Background indexer wakes GPU node, applies LLM spans, embeds chunks, and releases lease."""
    import json

    await fake_db.upsert_instance(
        "nb-vllm",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Auto Index"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Guide",
            content="Alpha paragraph.\n\nBeta paragraph.",
            source_type="markdown",
        ),
    )
    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                [
                                    {
                                        "start": 1,
                                        "end": 2,
                                        "title": "Overview",
                                        "summary": "Alpha and Beta overview.",
                                    }
                                ]
                            )
                        }
                    }
                ]
            },
        )
    )
    respx.post("http://192.168.1.150:8000/v1/embeddings").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.25, 0.75]}]},
        )
    )
    embed_settings = test_settings.model_copy(
        update={
            "memory_embedding_model": "qwen-32b",
            "notebook_chunking_model": "qwen-32b",
        }
    )
    async with httpx.AsyncClient() as client:
        status_out = await index_notebook_source_job(
            nb.id,
            src.id,
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=client,
            settings=embed_settings,
        )
    assert status_out == "ready_smart"
    assert "gpu-1" in fake_power_manager.wake_calls
    assert await fake_db.count_active_leases("gpu-1") == 0
    refreshed = await fake_db.get_notebook_source(nb.id, src.id)
    assert refreshed is not None
    assert refreshed.chunking_mode == "llm_logical"
    assert refreshed.indexing_status == "ready_smart"
    chunks = await fake_db.list_notebook_chunks(nb.id, source_id=src.id)
    assert len(chunks) == 1
    assert chunks[0].embedding == [0.25, 0.75]


async def test_notebook_source_reindex_api_enqueues_and_handles_404(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """POST /api/notebooks/{id}/sources/{sid}/reindex enqueues background indexing and validates 404."""
    enqueued: list[tuple[int, int]] = []

    async def _fake_nb_enqueue(notebook_id: int, source_id: int) -> int:
        enqueued.append((notebook_id, source_id))
        return len(enqueued)

    app = create_app(
        settings=test_settings,
        db=fake_db,
        power_manager=fake_power_manager,
        batch_enqueue_fn=fake_batch_enqueue,
        notebook_index_enqueue_fn=_fake_nb_enqueue,
        mount_ui_app=False,
    )
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Reindex"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Doc", content="Body text.", source_type="text"
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/notebooks/{nb.id}/sources/{src.id}/reindex",
            headers=auth_headers,
        )
        assert resp.status_code == 202
        assert resp.json()["indexing_status"] == "refining"
        assert enqueued == [(nb.id, src.id)]
        assert (
            await client.post(
                f"/api/notebooks/{nb.id}/sources/99999/reindex",
                headers=auth_headers,
            )
        ).status_code == 404


async def test_adaptive_notebook_context_full_stuffing_vs_rag_and_broad_fallback(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """Small notebooks stuff full sources deterministically; large ones use Hybrid RRF + broad fallback."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Adaptive NB"))
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Alpha Spec",
            content="Alpha details about wake latency.",
            source_type="markdown",
        ),
    )
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Beta Spec",
            content="Beta details about SSH poweroff.",
            source_type="markdown",
        ),
    )

    # 1. Fits 45% of 32k context -> full-context stuffing includes both sources even for broad query
    full_prompt, full_meta = await select_notebook_prompt_context(
        db=fake_db,
        notebook_id=nb.id,
        query="compare these",
        context_length=32768,
        settings=test_settings,
    )
    assert "[1] Alpha Spec" in full_prompt
    assert "[2] Beta Spec" in full_prompt
    assert len(full_meta) == 2

    # 2. Exceeds 45% of small context -> RAG path + broad-query fallback still returns lead chunks
    rag_prompt, rag_meta = await select_notebook_prompt_context(
        db=fake_db,
        notebook_id=nb.id,
        query="zzznomatch",
        context_length=20,
        settings=test_settings,
    )
    assert rag_prompt != ""
    assert len(rag_meta) >= 1

    # 3. Studio context covers both sources evenly
    studio_prompt, studio_meta = await select_notebook_studio_context(
        db=fake_db,
        notebook_id=nb.id,
        context_length=32768,
        settings=test_settings,
    )
    assert "Alpha Spec" in studio_prompt
    assert "Beta Spec" in studio_prompt
    assert len(studio_meta) == 2


async def test_notebook_prompt_blocks_include_database_source_ids(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """Both full-context and RAG prompt blocks expose database source_id=N on every [idx] header."""
    nb = await fake_db.create_notebook(
        NotebookUpsertRequest(title="Source ID Prompt NB")
    )
    temp_src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Deleted Earlier", content="old", source_type="markdown"
        ),
    )
    await fake_db.delete_notebook_source(nb.id, temp_src.id)
    lore = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Lorebook",
            content="Main lore content.",
            source_type="markdown",
        ),
    )
    assert lore.id != 1

    full_prompt, full_meta = await select_notebook_prompt_context(
        db=fake_db,
        notebook_id=nb.id,
        query="lore",
        context_length=32768,
        settings=test_settings,
    )
    assert f"[1] Lorebook (source_id={lore.id})" in full_prompt
    assert "source_id=N" in full_prompt
    assert "COMPLETE verbatim text" in full_prompt
    assert "1: Main lore content." in full_prompt
    assert full_meta[0]["full_context"] is True

    chunk = NotebookChunkRecord(
        id=1,
        notebook_id=nb.id,
        source_id=7,
        chunk_index=0,
        title="Lorebook",
        content="Chunk body.",
        token_count=3,
    )
    rag_prompt, _rag_meta = format_notebook_prompt_block([chunk])
    assert "[1] Lorebook (source_id=7)" in rag_prompt
    assert "source_id=N" in rag_prompt


async def test_select_notebook_prompt_context_uses_rag_above_full_context_cap(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """Sources exceeding notebook_full_context_max_tokens use Hybrid RRF RAG even on large n_ctx."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="RAG Cap NB"))
    ch1_body = "\n".join(
        f"Chapter 1 line {i}: dragon lore and castle." for i in range(1, 120)
    )
    ch2_body = "\n".join(
        f"Chapter 2 line {i}: ocean voyage and compass." for i in range(1, 120)
    )
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Chapter 1", content=ch1_body, source_type="markdown"
        ),
    )
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Chapter 2", content=ch2_body, source_type="markdown"
        ),
    )

    capped_settings = test_settings.model_copy(
        update={"notebook_full_context_max_tokens": 500}
    )
    prompt, meta = await select_notebook_prompt_context(
        db=fake_db,
        notebook_id=nb.id,
        query="dragon lore",
        context_length=262144,
        settings=capped_settings,
    )
    assert "COMPLETE verbatim text" not in prompt
    assert meta and all(not bool(item.get("full_context")) for item in meta)
    assert "Chapter 1" in prompt


async def test_notebooks_api_complete_crud_non_sequential_ids_and_404s(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    fake_batch_enqueue: FakeBatchEnqueue,
    auth_headers: dict[str, str],
) -> None:
    """Notebooks, JSON sources, and notes REST APIs cover full CRUD, PATCH, non-1 IDs, and 404s."""
    async with _client(
        settings=test_settings,
        db=fake_db,
        pm=fake_power_manager,
        batch_enqueue=fake_batch_enqueue,
    ) as client:
        nb_a = await client.post(
            "/api/notebooks",
            headers=auth_headers,
            json={"title": "Temp NB", "description": "to delete"},
        )
        assert nb_a.status_code == 200
        assert (
            await client.delete(
                f"/api/notebooks/{nb_a.json()['id']}", headers=auth_headers
            )
        ).status_code == 204

        nb_b = await client.post(
            "/api/notebooks",
            headers=auth_headers,
            json={"title": "Primary NB", "description": "initial desc"},
        )
        assert nb_b.status_code == 200
        nb_id = nb_b.json()["id"]
        assert nb_id != 1

        listed = await client.get("/api/notebooks", headers=auth_headers)
        assert listed.status_code == 200
        assert [n["id"] for n in listed.json()] == [nb_id]

        fetched = await client.get(f"/api/notebooks/{nb_id}", headers=auth_headers)
        assert fetched.status_code == 200
        assert fetched.json()["description"] == "initial desc"
        assert (
            await client.get("/api/notebooks/99999", headers=auth_headers)
        ).status_code == 404

        patched_nb = await client.patch(
            f"/api/notebooks/{nb_id}",
            headers=auth_headers,
            json={"title": "Updated NB", "description": "updated desc"},
        )
        assert patched_nb.status_code == 200
        assert patched_nb.json()["title"] == "Updated NB"
        assert patched_nb.json()["description"] == "updated desc"
        fetched_after = await client.get(
            f"/api/notebooks/{nb_id}", headers=auth_headers
        )
        assert fetched_after.json()["title"] == "Updated NB"
        assert (
            await client.patch(
                "/api/notebooks/99999",
                headers=auth_headers,
                json={"title": "Missing", "description": ""},
            )
        ).status_code == 404

        # JSON source create (non-1 ID) + PATCH + DELETE + 404s
        src1 = await client.post(
            f"/api/notebooks/{nb_id}/sources",
            headers=auth_headers,
            json={"title": "First", "content": "First body", "source_type": "markdown"},
        )
        assert src1.status_code == 200
        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/sources/{src1.json()['id']}",
                headers=auth_headers,
            )
        ).status_code == 204

        src2 = await client.post(
            f"/api/notebooks/{nb_id}/sources",
            headers=auth_headers,
            json={
                "title": "Second",
                "content": "# Heading\nBody line.",
                "source_type": "markdown",
            },
        )
        assert src2.status_code == 200
        src_id = src2.json()["id"]
        assert src_id != 1

        assert (
            await client.post(
                "/api/notebooks/99999/sources",
                headers=auth_headers,
                json={"title": "X", "content": "Y", "source_type": "markdown"},
            )
        ).status_code == 404

        toggled = await client.patch(
            f"/api/notebooks/{nb_id}/sources/{src_id}",
            headers=auth_headers,
            json={"enabled": False},
        )
        assert toggled.status_code == 200
        assert toggled.json()["enabled"] is False

        edited = await client.patch(
            f"/api/notebooks/{nb_id}/sources/{src_id}",
            headers=auth_headers,
            json={
                "title": "Second v2",
                "content": "# Revised\nUpdated body.\n\n# Part 2\nMore.",
            },
        )
        assert edited.status_code == 200
        assert edited.json()["title"] == "Second v2"
        assert edited.json()["chunk_count"] == 2
        assert edited.json()["content_sha256"] != src2.json()["content_sha256"]
        assert (
            await client.patch(
                f"/api/notebooks/{nb_id}/sources/99999",
                headers=auth_headers,
                json={"title": "Nope"},
            )
        ).status_code == 404

        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/sources/{src_id}", headers=auth_headers
            )
        ).status_code == 204
        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/sources/{src_id}", headers=auth_headers
            )
        ).status_code == 404

        # Notes create (non-1 ID) + DELETE + 404s
        n1 = await client.post(
            f"/api/notebooks/{nb_id}/notes",
            headers=auth_headers,
            json={"title": "Note 1", "content": "Body 1", "note_type": "note"},
        )
        assert n1.status_code == 200
        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/notes/{n1.json()['id']}",
                headers=auth_headers,
            )
        ).status_code == 204

        n2 = await client.post(
            f"/api/notebooks/{nb_id}/notes",
            headers=auth_headers,
            json={"title": "Note 2", "content": "Body 2", "note_type": "note"},
        )
        assert n2.status_code == 200
        note_id = n2.json()["id"]
        assert note_id != 1
        assert (
            await client.post(
                "/api/notebooks/99999/notes",
                headers=auth_headers,
                json={"title": "Missing", "content": "Body", "note_type": "note"},
            )
        ).status_code == 404
        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/notes/{note_id}", headers=auth_headers
            )
        ).status_code == 204
        assert (
            await client.delete(
                f"/api/notebooks/{nb_id}/notes/{note_id}", headers=auth_headers
            )
        ).status_code == 404

        # Deleting notebook detaches linked conversation back to standalone and 404s on repeat delete
        conv = await fake_db.create_conversation(title="Linked Chat", notebook_id=nb_id)
        assert (
            await client.delete(f"/api/notebooks/{nb_id}", headers=auth_headers)
        ).status_code == 204
        detached = await fake_db.get_conversation(conv.id)
        assert detached is not None and detached.notebook_id is None
        assert (
            await client.delete(f"/api/notebooks/{nb_id}", headers=auth_headers)
        ).status_code == 404


async def test_select_notebook_prompt_context_reads_sources_once_on_rag_fallback(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """RAG fallback inside select_notebook_prompt_context reuses enabled_sources without a second query."""
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Single Fetch NB"))
    await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Spec A",
            content="Detailed specification about wake timers and power leases.",
            source_type="markdown",
        ),
    )

    calls = 0
    orig_list_sources = fake_db.list_notebook_sources

    async def _counting_list_sources(notebook_id: int):
        nonlocal calls
        calls += 1
        return await orig_list_sources(notebook_id)

    fake_db.list_notebook_sources = _counting_list_sources  # type: ignore[method-assign]
    prompt, meta = await select_notebook_prompt_context(
        db=fake_db,
        notebook_id=nb.id,
        query="wake timers",
        context_length=20,
        settings=test_settings,
    )
    assert prompt != ""
    assert len(meta) >= 1
    assert calls == 1


@respx.mock
async def test_index_notebook_source_job_releases_lease_before_embeddings_and_batches_writes(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
) -> None:
    """Stage 2 indexing releases its LLM lease before calling embeddings and batches DB writes."""
    await fake_db.upsert_instance(
        "indexer-inst",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
        ),
    )
    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Batch Embed NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Guide",
            content="First topic body.\n\nSecond topic body.",
            source_type="markdown",
        ),
    )
    respx.post("http://192.168.1.150:8000/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                [
                                    {
                                        "start": 1,
                                        "end": 1,
                                        "title": "First",
                                        "summary": "S1",
                                    },
                                    {
                                        "start": 2,
                                        "end": 2,
                                        "title": "Second",
                                        "summary": "S2",
                                    },
                                ]
                            )
                        }
                    }
                ]
            },
        )
    )
    leases_during_embed: list[int] = []

    async def _embed_handler(_request: httpx.Request) -> httpx.Response:
        leases_during_embed.append(await fake_db.count_active_leases("gpu-1"))
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 0, "embedding": [0.1, 0.9]},
                    {"index": 1, "embedding": [0.8, 0.2]},
                ]
            },
        )

    respx.post("http://192.168.1.150:8000/v1/embeddings").mock(
        side_effect=_embed_handler
    )

    batch_calls: list[list[tuple[int, list[float]]]] = []
    orig_batch = fake_db.set_notebook_chunk_embeddings_batch

    async def _spy_batch(items: list[tuple[int, list[float]]]) -> None:
        batch_calls.append(list(items))
        await orig_batch(items)

    fake_db.set_notebook_chunk_embeddings_batch = _spy_batch  # type: ignore[method-assign]

    settings = test_settings.model_copy(
        update={
            "memory_embedding_model": "qwen-32b",
            "notebook_chunking_model": "qwen-32b",
        }
    )
    async with httpx.AsyncClient() as client:
        status_out = await index_notebook_source_job(
            nb.id,
            src.id,
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=client,
            settings=settings,
        )

    assert status_out == "ready_smart"
    assert leases_during_embed == [0]
    assert len(batch_calls) == 1
    assert len(batch_calls[0]) == 2
    chunks = await fake_db.list_notebook_chunks(nb.id, source_id=src.id)
    assert [c.embedding for c in chunks] == [[0.1, 0.9], [0.8, 0.2]]


async def test_save_notebook_source_and_reindex_conflict_and_noop_skip(
    fake_db: FakeDatabase,
    test_settings: Settings,
) -> None:
    """Shared save helper skips reindex on identical content and rejects stale expected_sha256."""
    from types import SimpleNamespace

    from llm_proxy.notebooks_rag import (
        SourceConflictError,
        resolve_editor_language,
        save_notebook_source_and_reindex,
    )

    assert resolve_editor_language("markdown") == "markdown"
    assert resolve_editor_language("md") == "markdown"
    assert resolve_editor_language("json") == "json"
    assert resolve_editor_language("python") == "python"
    assert resolve_editor_language("pdf") == "plaintext"
    assert resolve_editor_language("unknown") == "plaintext"

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Save Helper NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="Notes",
            content="Alpha content.",
            source_type="markdown",
        ),
    )

    enqueued_calls: list[int] = []

    async def _fake_enqueue(notebook_id: int, source_id: int) -> None:
        enqueued_calls.append(source_id)

    app_state = SimpleNamespace(notebook_index_enqueue_fn=_fake_enqueue)
    smart_settings = test_settings.model_copy(
        update={"notebook_smart_chunking_mode": "auto"}
    )

    # 1) Title-only / no-op content save must NOT enqueue smart indexing
    noop_res = await save_notebook_source_and_reindex(
        db=fake_db,
        app_state=app_state,
        settings=smart_settings,
        notebook_id=nb.id,
        source_id=src.id,
        title="Renamed Notes",
        content="Alpha content.",
        expected_sha256=src.content_sha256,
        actor="tester",
    )
    assert noop_res is not None
    assert noop_res.source.title == "Renamed Notes"
    assert noop_res.content_changed is False
    assert noop_res.reindexed is False
    assert enqueued_calls == []

    # 2) Stale expected_sha256 raises SourceConflictError without mutating content
    with pytest.raises(SourceConflictError) as exc_info:
        await save_notebook_source_and_reindex(
            db=fake_db,
            app_state=app_state,
            settings=smart_settings,
            notebook_id=nb.id,
            source_id=src.id,
            title="Conflict",
            content="Beta content.",
            expected_sha256="0" * 64,
            actor="tester",
        )
    assert exc_info.value.current_source.content == "Alpha content."
    assert enqueued_calls == []

    # 3) Changed content updates source, triggers reindex, and records audit event
    saved_res = await save_notebook_source_and_reindex(
        db=fake_db,
        app_state=app_state,
        settings=smart_settings,
        notebook_id=nb.id,
        source_id=src.id,
        title="Renamed Notes",
        content="Beta content.",
        expected_sha256=src.content_sha256,
        actor="tester",
    )
    assert saved_res is not None
    assert saved_res.content_changed is True
    assert saved_res.reindexed is True
    assert saved_res.source.content == "Beta content."
    assert enqueued_calls == [src.id]
    assert any(
        ev.action == "notebook.source.update" and ev.target == f"{nb.id}:{src.id}"
        for ev in fake_db.audit_events
    )


@respx.mock
async def test_index_notebook_source_job_resolves_synced_instance_model_and_strips_think_tags(
    test_settings: Settings,
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
) -> None:
    """Smart indexing falls back to instance.models[0] when model_name is blank and strips <think> tags."""
    await fake_db.upsert_instance(
        "strata-multi",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="",
            llm_base_url="http://192.168.1.180:8080",
        ),
    )
    await fake_db.set_instance_models("strata-multi", ["qwen-synced-35b"])

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Synced Model NB"))
    src = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="sheet.md",
            content="# Intro\n\nCharacter bio.\n\n# Arc\n\nStory arc details.",
            source_type="markdown",
        ),
    )

    seen_payloads: list[dict[str, object]] = []

    def _handle_chat(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                "<think>Blocks [B0] and [B1] are intro, [B2] and [B3] are arc.</think>\n"
                                '[{"start": 0, "end": 3, "title": "Full Sheet", "summary": "Bio and arc."}]'
                            )
                        }
                    }
                ]
            },
        )

    respx.post("http://192.168.1.180:8080/v1/chat/completions").mock(
        side_effect=_handle_chat
    )

    settings = test_settings.model_copy(
        update={"notebook_chunking_model": "", "memory_embedding_model": ""}
    )
    async with httpx.AsyncClient() as http_client:
        final_status = await index_notebook_source_job(
            nb.id,
            src.id,
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=http_client,
            settings=settings,
        )

    assert final_status == "ready_smart"
    assert len(seen_payloads) == 1
    assert seen_payloads[0].get("model") == "qwen-synced-35b"
    updated = await fake_db.get_notebook_source(nb.id, src.id)
    assert updated is not None
    assert updated.indexing_status == "ready_smart"
    assert updated.chunking_mode == "llm_logical"


async def test_sweep_failed_notebook_sources_retries_bounded_batch(
    fake_db: FakeDatabase,
    fake_power_manager: FakePowerManager,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sweep_failed_notebook_sources retries up to limit failed sources and ignores ready ones."""
    from llm_proxy import notebooks_rag

    nb = await fake_db.create_notebook(NotebookUpsertRequest(title="Sweep NB"))
    s_ready = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="ready.md", content="Already ready.", source_type="markdown"
        ),
    )
    s_fail1 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="fail1.md", content="Needs retry 1.", source_type="markdown"
        ),
    )
    s_fail2 = await fake_db.add_notebook_source(
        nb.id,
        NotebookSourceCreateRequest(
            title="fail2.md", content="Needs retry 2.", source_type="markdown"
        ),
    )
    await fake_db.set_notebook_source_indexing_status(nb.id, s_ready.id, "ready_smart")
    await fake_db.set_notebook_source_indexing_status(nb.id, s_fail1.id, "failed")
    await fake_db.set_notebook_source_indexing_status(nb.id, s_fail2.id, "failed")

    retried: list[tuple[int, int]] = []

    async def _fake_job(
        notebook_id: int,
        source_id: int,
        *,
        db: object,
        power_manager: object,
        http_client: object,
        settings: object,
    ) -> str:
        retried.append((notebook_id, source_id))
        await fake_db.set_notebook_source_indexing_status(
            notebook_id, source_id, "ready_smart"
        )
        return "ready_smart"

    monkeypatch.setattr(notebooks_rag, "index_notebook_source_job", _fake_job)

    async with httpx.AsyncClient() as http_client:
        processed = await notebooks_rag.sweep_failed_notebook_sources(
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=http_client,
            settings=test_settings,
            limit=1,
        )
        assert processed == 1
        assert len(retried) == 1
        assert retried[0][1] in {s_fail1.id, s_fail2.id}

        processed_rest = await notebooks_rag.sweep_failed_notebook_sources(
            db=fake_db,
            power_manager=fake_power_manager,
            http_client=http_client,
            settings=test_settings,
            limit=10,
        )
        assert processed_rest == 1
        assert {sid for _, sid in retried} == {s_fail1.id, s_fail2.id}

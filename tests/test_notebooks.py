"""Phase 6 (Notebooks) unit & API tests for Notebooks, Sources (MD/TXT/PDF), Chunks, Notes, and RAG."""

import io

import httpx
import pytest
import respx
from pydantic import ValidationError
from pypdf import PdfWriter

from llm_proxy.config import Settings
from llm_proxy.models import (
    InstanceUpsertRequest,
    NotebookNoteCreateRequest,
    NotebookSourceCreateRequest,
    NotebookUpsertRequest,
)
from llm_proxy.notebooks_rag import (
    chunk_document_text,
    compute_rrf_score,
    cosine_similarity,
    extract_text_from_upload,
    format_notebook_prompt_block,
    select_notebook_context,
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
            await client.get("/api/notebooks", headers={"Authorization": "Bearer wrong"})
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
            files={"file": ("spec.md", b"# Power\nWoL UDP port 9.\n\n# Auth\nBearer token.", "text/markdown")},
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

        # Pin a note
        note = await client.post(
            f"/api/notebooks/{nb_id}/notes",
            headers=auth_headers,
            json={"title": "Key Finding", "content": "WoL uses UDP port 9.", "note_type": "note"},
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
        assert (await client.get("/api/notebooks/99999", headers=auth_headers)).status_code == 404

        assert (
            await client.delete(f"/api/notebooks/{nb_id}/notes/{note_id}", headers=auth_headers)
        ).status_code == 204
        assert (
            await client.delete(f"/api/notebooks/{nb_id}/sources/{src_id}", headers=auth_headers)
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
        extract_text_from_upload(b"%PDF-1.4\n1 0 obj\n<< /JavaScript (alert(1)) >>\n%%EOF", filename="evil.pdf")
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

    embed_settings = test_settings.model_copy(update={"memory_embedding_model": "bge-m3"})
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

"""Notebooks document extraction (MD/TXT/PDF), chunking, and Hybrid RRF retrieval."""

import io
import logging
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from llm_proxy.config import Settings
from llm_proxy.models import (
    NotebookChunkRecord,
    NotebookSourceCreateRequest,
    NotebookSourceRecord,
    NotebookSourceType,
)
from llm_proxy.protocols import DatabaseProtocol

logger = logging.getLogger(__name__)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_MAX_CHUNKS_PER_UPLOAD = 200
_MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MiB for PDFs / docs
_MAX_PDF_PAGES = 200
_MAX_EXTRACTED_CHARS = 500_000
_TEXT_EXTS = frozenset({".txt", ".md", ".markdown", ".rst", ""})
_FORBIDDEN_MAGIC_PREFIXES = (
    b"MZ",  # Windows PE/EXE/DLL
    b"\x7fELF",  # Linux ELF binary
    b"\xca\xfe\xba\xbe",  # Mach-O / Java class
    b"\xcf\xfa\xed\xfe",  # Mach-O 64-bit
    b"PK\x03\x04",  # ZIP / JAR / Office macro container
    b"%!PS",  # PostScript
    b"#!",  # Shell/script shebang
)
_DANGEROUS_PDF_TOKENS = (
    b"/JavaScript",
    b"/JS",
    b"/Launch",
    b"/EmbeddedFile",
    b"/OpenAction",
    b"/AA",
    b"/RichMedia",
)
_CONTROL_BYTES_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def compute_rrf_score(ranks: Sequence[int | None], *, k: int = 60) -> float:
    """Compute Reciprocal Rank Fusion score across 1-based rank lists."""
    return sum(1.0 / (k + rank) for rank in ranks if rank is not None and rank >= 1)


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Return cosine similarity in [-1.0, 1.0], or 0.0 for empty/mismatched vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def extract_text_from_upload(
    raw_bytes: bytes,
    *,
    filename: str = "",
) -> tuple[str, NotebookSourceType]:
    """Validate and extract UTF-8 text from a .txt, .md, or .pdf upload with malware guards."""
    if not raw_bytes:
        raise ValueError("Uploaded source cannot be empty")
    if len(raw_bytes) > _MAX_UPLOAD_BYTES:
        raise ValueError("Uploaded source exceeds 5 MiB size limit")

    if filename and (
        "\x00" in filename
        or len(filename) > 255
        or "/" in filename
        or "\\" in filename
        or ".." in filename
    ):
        raise ValueError("Invalid upload filename")

    if any(raw_bytes.startswith(prefix) for prefix in _FORBIDDEN_MAGIC_PREFIXES):
        raise ValueError("Executable, archive, or script payloads are not allowed")

    ext = Path(filename).suffix.lower() if filename else ""
    if ext == ".pdf":
        if b"%PDF-" not in raw_bytes[:1024]:
            raise ValueError("Invalid PDF header")
        if any(token in raw_bytes for token in _DANGEROUS_PDF_TOKENS):
            raise ValueError("PDF contains disallowed active content (JavaScript, Launch, or EmbeddedFile)")
        try:
            reader = PdfReader(io.BytesIO(raw_bytes))
            if len(reader.pages) > _MAX_PDF_PAGES:
                raise ValueError(f"PDF exceeds maximum {_MAX_PDF_PAGES} page limit")
            pages: list[str] = []
            total_chars = 0
            for page in reader.pages:
                page_txt = (page.extract_text() or "").strip()
                if page_txt:
                    total_chars += len(page_txt)
                    if total_chars > _MAX_EXTRACTED_CHARS:
                        raise ValueError("Extracted PDF text exceeds maximum allowed size")
                    pages.append(page_txt)
            text = "\n\n".join(pages).strip()
        except ValueError:
            raise
        except (PdfReadError, OSError) as exc:
            raise ValueError("Failed to parse PDF document") from exc
        if not text:
            raise ValueError("Uploaded PDF contains no extractable text")
        return text, "pdf"

    if ext not in _TEXT_EXTS:
        raise ValueError("Only .txt, .md, .markdown, .rst, and .pdf sources are supported")
    if _CONTROL_BYTES_RE.search(raw_bytes):
        raise ValueError("Text source contains disallowed binary or control bytes")
    try:
        text = raw_bytes.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ValueError("Uploaded document must be valid UTF-8 text") from exc
    if len(text) > _MAX_EXTRACTED_CHARS:
        raise ValueError("Uploaded document exceeds maximum extracted text limit")
    if not text:
        raise ValueError("Uploaded document contains no text to index")
    source_type: NotebookSourceType = "markdown" if ext in {".md", ".markdown"} else "text"
    return text, source_type


def chunk_document_text(
    base_title: str,
    text: str,
    *,
    max_chars: int = 1000,
    overlap: int = 150,
) -> list[tuple[str, str]]:
    """Split a document by Markdown headings and paragraphs into overlapping RAG chunks."""
    cleaned = text.strip()
    if not cleaned:
        return []
    safe_title = base_title.strip() or "Source"
    safe_max = max(200, max_chars)
    safe_overlap = max(0, min(overlap, safe_max // 2))

    sections: list[tuple[str, list[str]]] = []
    cur_heading = ""
    cur_lines: list[str] = []
    for line in cleaned.splitlines():
        match = _HEADING_RE.match(line.strip())
        if match:
            if cur_lines:
                sections.append((cur_heading, cur_lines))
                cur_lines = []
            cur_heading = match.group(2).strip()
        else:
            cur_lines.append(line)
    if cur_lines:
        sections.append((cur_heading, cur_lines))

    chunks: list[tuple[str, str]] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        sec_title = f"{safe_title} — {heading}" if heading else safe_title
        if len(body) <= safe_max:
            chunks.append((sec_title, body))
        else:
            start = 0
            part = 1
            while start < len(body) and len(chunks) < _MAX_CHUNKS_PER_UPLOAD:
                end = min(len(body), start + safe_max)
                if end < len(body):
                    split_at = body.rfind("\n", start + safe_max // 2, end)
                    if split_at == -1:
                        split_at = body.rfind(" ", start + safe_max // 2, end)
                    if split_at > start:
                        end = split_at
                piece = body[start:end].strip()
                if piece:
                    chunks.append((f"{sec_title} (part {part})", piece))
                    part += 1
                if end >= len(body):
                    break
                start = max(start + 1, end - safe_overlap)
        if len(chunks) >= _MAX_CHUNKS_PER_UPLOAD:
            break
    return chunks[:_MAX_CHUNKS_PER_UPLOAD]


async def ingest_source_to_notebook(
    db: DatabaseProtocol,
    notebook_id: int,
    *,
    title: str,
    raw_bytes: bytes,
    filename: str = "",
) -> NotebookSourceRecord:
    """Validate, extract text, chunk, and persist a source document inside a Notebook."""
    text, source_type = extract_text_from_upload(raw_bytes, filename=filename)
    doc_title = title.strip() or (Path(filename).stem if filename else "Pasted Source")
    return await db.add_notebook_source(
        notebook_id,
        NotebookSourceCreateRequest(
            title=doc_title[:120],
            content=text,
            source_type=source_type,
            enabled=True,
        ),
    )


async def fetch_query_embedding(
    *,
    query: str,
    db: DatabaseProtocol,
    settings: Settings,
    http_client: httpx.AsyncClient | None,
) -> list[float] | None:
    """Fetch a query embedding from a configured /v1/embeddings instance, or None on fallback."""
    model_name = settings.memory_embedding_model.strip()
    if not model_name or http_client is None or not query.strip():
        return None
    instances = await db.list_instances()
    target_inst = next(
        (
            inst
            for inst in instances
            if inst.enabled and (inst.model_name == model_name or model_name in inst.models)
        ),
        None,
    )
    if target_inst is None:
        return None

    api_key = await db.get_instance_api_key(target_inst.instance_name)
    url = f"{target_inst.llm_base_url.rstrip('/')}/v1/embeddings"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        resp = await http_client.post(
            url,
            headers=headers,
            json={"model": model_name, "input": query[:4000]},
            timeout=5.0,
        )
        if resp.status_code >= 400:
            return None
        parsed = resp.json()
        data = parsed.get("data", []) if isinstance(parsed, dict) else []
        if isinstance(data, list) and data and isinstance(data[0], dict):
            vec = data[0].get("embedding")
            if isinstance(vec, list) and vec:
                floats = [float(x) for x in vec]
                if all(math.isfinite(f) for f in floats):
                    return floats
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
        logger.debug("Embedding lookup failed; falling back to lexical RAG: %s", type(exc).__name__)
    return None


async def select_notebook_context(
    *,
    db: DatabaseProtocol,
    notebook_id: int,
    query: str,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
) -> list[NotebookChunkRecord]:
    """Select relevant chunks from enabled sources in a Notebook using Hybrid RRF."""
    sources = await db.list_notebook_sources(notebook_id)
    enabled_sources = {s.id: s for s in sources if s.enabled}
    if not enabled_sources:
        return []

    all_chunks = await db.list_notebook_chunks(notebook_id)
    candidates = {c.id: c for c in all_chunks if c.source_id in enabled_sources}
    if not candidates:
        return []

    lexical_hits = await db.search_notebook_chunks_lexical(
        notebook_id,
        query,
        limit=max(20, settings.memory_top_k * 4),
    )
    lexical_ranks: dict[int, int] = {
        chunk.id: idx + 1
        for idx, (chunk, _score) in enumerate(lexical_hits)
        if chunk.source_id in enabled_sources
    }

    query_vec = await fetch_query_embedding(
        query=query,
        db=db,
        settings=settings,
        http_client=http_client,
    )
    semantic_ranks: dict[int, int] = {}
    if query_vec is not None:
        sim_scores: list[tuple[int, float]] = []
        for chunk_id, chunk in candidates.items():
            if chunk.embedding:
                sim = cosine_similarity(query_vec, chunk.embedding)
                if sim >= 0.25:
                    sim_scores.append((chunk_id, sim))
        sim_scores.sort(key=lambda item: (-item[1], item[0]))
        semantic_ranks = {
            chunk_id: idx + 1 for idx, (chunk_id, _sim) in enumerate(sim_scores)
        }

    scored: list[tuple[NotebookChunkRecord, float]] = []
    for chunk_id, chunk in candidates.items():
        ranks = [lexical_ranks.get(chunk_id), semantic_ranks.get(chunk_id)]
        if any(r is not None for r in ranks):
            scored.append((chunk, compute_rrf_score(ranks)))

    scored.sort(key=lambda item: (-item[1], item[0].source_id, item[0].chunk_index))
    top_chunks = [chunk for chunk, _score in scored[: settings.memory_top_k]]

    selected: list[NotebookChunkRecord] = []
    used_chars = 0
    for chunk in top_chunks:
        chunk_len = len(chunk.title) + len(chunk.content) + 16
        if selected and used_chars + chunk_len > settings.memory_max_chars:
            break
        selected.append(chunk)
        used_chars += chunk_len
    return selected


def format_notebook_prompt_block(
    chunks: list[NotebookChunkRecord],
) -> tuple[str, list[dict[str, Any]]]:
    """Format retrieved Notebook chunks with [N] citation markers and UI metadata."""
    if not chunks:
        return "", []
    blocks: list[str] = []
    sources_meta: list[dict[str, Any]] = []
    for idx, chunk in enumerate(chunks, start=1):
        blocks.append(f"[{idx}] {chunk.title}\n{chunk.content}")
        sources_meta.append(
            {
                "index": idx,
                "title": chunk.title,
                "source_id": chunk.source_id,
                "snippet": chunk.content[:240],
            }
        )
    prompt = (
        "Notebook Sources (answer using these sources and cite them inline as [1], [2], etc.):\n"
        + "\n\n".join(blocks)
    )
    return prompt, sources_meta

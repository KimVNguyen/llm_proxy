"""Notebooks ingestion, Stage 2 LLM indexing, and Hybrid RRF retrieval."""

import asyncio
import hashlib
import json
import logging
import math
import re
from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from llm_proxy.config import Settings
from llm_proxy.models import (
    ChatConversation,
    ConversationNotFoundError,
    LLMProxyError,
    NotebookChunkInput,
    NotebookChunkRecord,
    NotebookIndexingStatus,
    NotebookNotFoundError,
    NotebookSourceCreateRequest,
    NotebookSourceRecord,
    format_conversation_markdown,
)
from llm_proxy.notebooks_chunking import (
    _MAX_CHUNKS_PER_UPLOAD,
    _MAX_EXTRACTED_CHARS,
    AtomicBlock,
    _estimate_chunk_tokens,
    build_structural_chunks,
    chunk_document_text,
    extract_text_from_upload,
    parse_atomic_blocks,
)
from llm_proxy.protocols import DatabaseProtocol, PowerManagerProtocol

logger = logging.getLogger(__name__)

__all__ = [
    "AtomicBlock",
    "build_structural_chunks",
    "chunk_document_text",
    "compute_rrf_score",
    "cosine_similarity",
    "extract_text_from_upload",
    "fetch_query_embedding",
    "format_notebook_prompt_block",
    "index_notebook_source_job",
    "ingest_source_to_notebook",
    "llm_logical_chunk_blocks",
    "maybe_enqueue_notebook_index",
    "parse_atomic_blocks",
    "save_conversation_as_notebook_source",
    "select_notebook_context",
    "select_notebook_prompt_context",
    "select_notebook_studio_context",
]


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


async def save_conversation_as_notebook_source(
    db: DatabaseProtocol,
    *,
    notebook_id: int,
    conversation_id: int,
) -> tuple[ChatConversation, NotebookSourceRecord]:
    """Snapshot a chat conversation's transcript as an indexed Markdown source in a Notebook."""
    nb = await db.get_notebook(notebook_id)
    if nb is None:
        raise NotebookNotFoundError(f"Notebook {notebook_id} not found")
    conv = await db.get_conversation(conversation_id)
    if conv is None:
        raise ConversationNotFoundError(f"Conversation {conversation_id} not found")
    messages = await db.list_chat_messages(conversation_id)
    if not any(msg.content.strip() for msg in messages):
        raise ValueError("Conversation has no messages to save as a source")
    transcript = format_conversation_markdown(
        conv, messages, include_reasoning=False
    ).strip()
    transcript = transcript[:_MAX_EXTRACTED_CHARS]
    base_title = conv.title.strip() or f"Chat #{conv.id}"
    source_title = f"Chat: {base_title}"[:120]
    saved = await db.add_notebook_source(
        notebook_id,
        NotebookSourceCreateRequest(
            title=source_title,
            content=transcript,
            source_type="markdown",
            enabled=True,
            origin_conversation_id=conversation_id,
        ),
    )
    return conv, saved


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)


def _extract_json_array(raw: str) -> list[dict[str, Any]] | None:
    text = _THINK_BLOCK_RE.sub("", raw).strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start_idx = text.find("[")
    end_idx = text.rfind("]")
    if start_idx == -1 or end_idx <= start_idx:
        return None
    try:
        parsed = json.loads(text[start_idx : end_idx + 1])
    except ValueError:
        return None
    if not isinstance(parsed, list):
        return None
    return [item for item in parsed if isinstance(item, dict)]


async def llm_logical_chunk_blocks(
    base_title: str,
    text: str,
    *,
    client: httpx.AsyncClient,
    target_url: str,
    headers: dict[str, str],
    upstream_model: str,
    window_tokens: int = 4000,
) -> list[NotebookChunkInput] | None:
    """Group atomic blocks at logical topic boundaries via index-only LLM span selection."""
    blocks = parse_atomic_blocks(text)
    if not blocks:
        return None

    safe_title = base_title.strip() or "Source"
    safe_window = max(500, window_tokens)
    windows: list[list[AtomicBlock]] = []
    cur_win: list[AtomicBlock] = []
    cur_tok = 0
    for blk in blocks:
        if cur_win and cur_tok + blk.token_count > safe_window:
            windows.append(cur_win)
            cur_win = [blk]
            cur_tok = blk.token_count
        else:
            cur_win.append(blk)
            cur_tok += blk.token_count
    if cur_win:
        windows.append(cur_win)

    result_chunks: list[NotebookChunkInput] = []
    for win in windows:
        first_id = win[0].block_id
        last_id = win[-1].block_id
        block_map = {b.block_id: b for b in win}
        prompt_blocks = "\n\n".join(
            f"[B{b.block_id}] ({b.heading_path or 'Body'})\n{b.text}" for b in win
        )
        payload: dict[str, Any] = {
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You segment documents into logical topic chunks using ONLY block IDs. "
                        "Return strictly a JSON array of objects with keys: "
                        '"start" (int), "end" (int), "title" (short topic title), '
                        '"summary" (1-2 sentence retrieval context summary). '
                        f"Every block ID from {first_id} to {last_id} must be covered contiguously "
                        "without rewriting any source text."
                    ),
                },
                {"role": "user", "content": prompt_blocks},
            ],
            "stream": False,
            "temperature": 0.1,
        }
        if upstream_model:
            payload["model"] = upstream_model

        try:
            resp = await client.post(
                target_url, headers=headers, json=payload, timeout=90.0
            )
            if resp.status_code >= 400:
                logger.warning(
                    "Smart chunking upstream returned HTTP %s for model=%s",
                    resp.status_code,
                    upstream_model or "(empty)",
                )
                return None
            data = resp.json()
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            logger.warning(
                "Smart chunking upstream request failed (%s) for model=%s",
                type(exc).__name__,
                upstream_model or "(empty)",
            )
            return None

        choices = data.get("choices") if isinstance(data, dict) else None
        msg = (
            choices[0].get("message") if isinstance(choices, list) and choices else None
        )
        raw_content = str(msg.get("content", "") if isinstance(msg, dict) else "")
        spans = _extract_json_array(raw_content)
        if not spans:
            logger.warning(
                "Smart chunking failed to extract JSON span array (model=%s, chars=%d)",
                upstream_model or "(empty)",
                len(raw_content),
            )
            return None

        # Normalize, sort, clamp, and repair any skipped block IDs in [first_id..last_id]
        parsed_spans: list[tuple[int, int, str, str]] = []
        for sp in spans:
            try:
                s_id = max(first_id, min(last_id, int(sp["start"])))
                e_id = max(s_id, min(last_id, int(sp["end"])))
            except (KeyError, TypeError, ValueError):
                continue
            sp_title = str(sp.get("title", "")).strip()
            sp_summary = str(sp.get("summary", "")).strip()
            parsed_spans.append((s_id, e_id, sp_title, sp_summary))

        if not parsed_spans:
            return None
        parsed_spans.sort(key=lambda item: (item[0], item[1]))

        cursor = first_id
        for s_id, e_id, sp_title, sp_summary in parsed_spans:
            if s_id > cursor:
                gap_blocks = [
                    block_map[bid] for bid in range(cursor, s_id) if bid in block_map
                ]
                if gap_blocks:
                    gap_body = "\n\n".join(b.text for b in gap_blocks).strip()
                    if gap_body:
                        heading = gap_blocks[0].heading_path
                        result_chunks.append(
                            NotebookChunkInput(
                                title=(
                                    f"{safe_title} — {heading}"
                                    if heading
                                    else safe_title
                                )[:240],
                                content=gap_body,
                                heading_path=heading[:240],
                                token_count=_estimate_chunk_tokens(gap_body),
                                start_char=gap_blocks[0].start_char,
                                end_char=gap_blocks[-1].end_char,
                            )
                        )
            eff_start = max(s_id, cursor)
            if eff_start > e_id:
                continue
            span_blocks = [
                block_map[bid] for bid in range(eff_start, e_id + 1) if bid in block_map
            ]
            if span_blocks:
                span_body = "\n\n".join(b.text for b in span_blocks).strip()
                if span_body:
                    heading = span_blocks[0].heading_path
                    chunk_title = (
                        f"{safe_title} — {sp_title}" if sp_title else safe_title
                    )
                    result_chunks.append(
                        NotebookChunkInput(
                            title=chunk_title[:240],
                            content=span_body,
                            context_summary=sp_summary[:500],
                            heading_path=heading[:240],
                            token_count=_estimate_chunk_tokens(span_body),
                            start_char=span_blocks[0].start_char,
                            end_char=span_blocks[-1].end_char,
                        )
                    )
            cursor = e_id + 1

        if cursor <= last_id:
            tail_blocks = [
                block_map[bid] for bid in range(cursor, last_id + 1) if bid in block_map
            ]
            if tail_blocks:
                tail_body = "\n\n".join(b.text for b in tail_blocks).strip()
                if tail_body:
                    heading = tail_blocks[0].heading_path
                    result_chunks.append(
                        NotebookChunkInput(
                            title=(
                                f"{safe_title} — {heading}" if heading else safe_title
                            )[:240],
                            content=tail_body,
                            heading_path=heading[:240],
                            token_count=_estimate_chunk_tokens(tail_body),
                            start_char=tail_blocks[0].start_char,
                            end_char=tail_blocks[-1].end_char,
                        )
                    )

    return result_chunks[:_MAX_CHUNKS_PER_UPLOAD] if result_chunks else None


async def _fetch_embeddings_from_instance(
    texts: list[str],
    *,
    db: DatabaseProtocol,
    settings: Settings,
    http_client: httpx.AsyncClient,
    timeout: float = 30.0,
) -> list[list[float]] | None:
    """Resolve the configured embeddings instance once and embed one or more texts."""
    model_name = settings.memory_embedding_model.strip()
    if not model_name or not texts:
        return None
    instances = await db.list_instances()
    target_inst = next(
        (
            inst
            for inst in instances
            if inst.enabled
            and (inst.model_name == model_name or model_name in inst.models)
        ),
        None,
    )
    if target_inst is None:
        return None

    api_key = ""
    upstream_model = model_name
    get_meta = getattr(db, "get_instance_dispatch_meta", None)
    if get_meta is not None:
        raw_key, mapped_model = await get_meta(target_inst.instance_name, model_name)
        if target_inst.has_api_key:
            api_key = raw_key
        if mapped_model:
            upstream_model = mapped_model
    else:
        if target_inst.has_api_key:
            api_key = await db.get_instance_api_key(target_inst.instance_name)
        if hasattr(db, "get_instance_upstream_model_id"):
            upstream_model = await db.get_instance_upstream_model_id(
                target_inst.instance_name, model_name
            )

    url = f"{target_inst.llm_base_url.rstrip('/')}/v1/embeddings"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    input_payload: str | list[str] = (
        texts[0][:4000] if len(texts) == 1 else [t[:4000] for t in texts]
    )
    try:
        resp = await http_client.post(
            url,
            headers=headers,
            json={"model": upstream_model, "input": input_payload},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return None
        parsed = resp.json()
        data = parsed.get("data", []) if isinstance(parsed, dict) else []
        if not isinstance(data, list) or len(data) != len(texts):
            return None
        vectors: list[list[float]] = []
        for item in sorted(
            [d for d in data if isinstance(d, dict)],
            key=lambda d: int(d.get("index", 0)),
        ):
            vec = item.get("embedding")
            if not isinstance(vec, list) or not vec:
                return None
            floats = [float(x) for x in vec]
            if not all(math.isfinite(f) for f in floats):
                return None
            vectors.append(floats)
        return vectors if len(vectors) == len(texts) else None
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
        logger.debug("Embedding request failed: %s", type(exc).__name__)
        return None


async def _embed_texts_batch(
    texts: list[str],
    *,
    db: DatabaseProtocol,
    settings: Settings,
    http_client: httpx.AsyncClient,
) -> list[list[float]] | None:
    return await _fetch_embeddings_from_instance(
        texts, db=db, settings=settings, http_client=http_client, timeout=30.0
    )


async def maybe_enqueue_notebook_index(
    app_state: Any,
    db: DatabaseProtocol,
    settings: Settings,
    *,
    notebook_id: int,
    source_id: int,
    force: bool = False,
) -> bool:
    """Enqueue background smart chunking/embedding if configured and enqueue hook is available."""
    mode = getattr(settings, "notebook_smart_chunking_mode", "auto")
    if not force and mode != "auto":
        return False
    if mode == "off" and not force:
        return False
    enqueue_fn = getattr(app_state, "notebook_index_enqueue_fn", None)
    if enqueue_fn is None:
        return False
    await db.set_notebook_source_indexing_status(notebook_id, source_id, "refining")
    await enqueue_fn(notebook_id, source_id)
    return True


async def index_notebook_source_job(
    notebook_id: int,
    source_id: int,
    *,
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    http_client: httpx.AsyncClient,
    settings: Settings,
) -> NotebookIndexingStatus:
    """Wake target GPU if needed, run LLM logical chunking + embeddings, and swap chunks."""
    from llm_proxy.db import NodeSelector
    from llm_proxy.dispatch import acquire_and_prepare_upstream

    source = await db.get_notebook_source(notebook_id, source_id)
    if source is None:
        return "failed"

    await db.set_notebook_source_indexing_status(notebook_id, source_id, "refining")
    selector = NodeSelector(db)
    requested_model = settings.notebook_chunking_model.strip() or None
    stack = AsyncExitStack()
    final_status: NotebookIndexingStatus = "ready_fast"

    try:
        async with AsyncExitStack() as stack:
            try:
                node, instance = await selector.select_target(model=requested_model)
            except LLMProxyError:
                await db.set_notebook_source_indexing_status(
                    notebook_id, source_id, "ready_fast"
                )
                return "ready_fast"

            effective_model = (
                requested_model
                or (
                    instance.model_name.strip()
                    if instance and instance.model_name
                    else ""
                )
                or (instance.models[0] if instance and instance.models else "")
                or ""
            )
            prepared = await acquire_and_prepare_upstream(
                stack,
                db=db,
                power_manager=power_manager,
                node=node,
                instance=instance,
                path="/v1/chat/completions",
                model=effective_model,
                lease_owner="notebook-indexer",
                use_memory_queue=True,
            )
            target = prepared.target
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if target.auth_header:
                headers["Authorization"] = target.auth_header

            smart_chunks = await llm_logical_chunk_blocks(
                source.title,
                source.content,
                client=http_client,
                target_url=target.target_url,
                headers=headers,
                upstream_model=target.upstream_model,
                window_tokens=settings.notebook_smart_chunk_window_tokens,
            )

        if smart_chunks:
            persisted = await db.replace_notebook_chunks(
                notebook_id,
                source_id,
                smart_chunks,
                chunking_mode="llm_logical",
                indexing_status="ready_smart",
            )
            final_status = "ready_smart"
        else:
            await db.set_notebook_source_indexing_status(
                notebook_id, source_id, "failed"
            )
            persisted = await db.list_notebook_chunks(notebook_id, source_id=source_id)
            final_status = "failed"

        if persisted and settings.memory_embedding_model.strip():
            texts = [
                f"{ch.title}\n{ch.context_summary}\n{ch.content}".strip()
                for ch in persisted
            ]
            vectors = await _embed_texts_batch(
                texts, db=db, settings=settings, http_client=http_client
            )
            if vectors:
                batch_setter = getattr(db, "set_notebook_chunk_embeddings_batch", None)
                if batch_setter is not None:
                    await batch_setter(
                        [
                            (ch.id, vec)
                            for ch, vec in zip(persisted, vectors, strict=True)
                        ]
                    )
                else:
                    for ch, vec in zip(persisted, vectors, strict=True):
                        await db.set_notebook_chunk_embedding(ch.id, vec)
        return final_status
    except (httpx.HTTPError, LLMProxyError, ValueError, RuntimeError, OSError) as exc:
        logger.warning(
            "Smart indexing failed for notebook=%s source=%s (%s)",
            notebook_id,
            source_id,
            type(exc).__name__,
        )
        await db.set_notebook_source_indexing_status(notebook_id, source_id, "failed")
        return "failed"


async def fetch_query_embedding(
    *,
    query: str,
    db: DatabaseProtocol,
    settings: Settings,
    http_client: httpx.AsyncClient | None,
) -> list[float] | None:
    """Fetch a query embedding from a configured /v1/embeddings instance, or None on fallback."""
    if http_client is None or not query.strip():
        return None
    vectors = await _fetch_embeddings_from_instance(
        [query], db=db, settings=settings, http_client=http_client, timeout=5.0
    )
    return vectors[0] if vectors else None


async def select_notebook_context(
    *,
    db: DatabaseProtocol,
    notebook_id: int,
    query: str,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
    enabled_sources: dict[int, NotebookSourceRecord] | None = None,
) -> list[NotebookChunkRecord]:
    """Select relevant chunks from enabled sources in a Notebook using SQL Hybrid RRF."""
    if enabled_sources is None:
        sources = await db.list_notebook_sources(notebook_id)
        enabled_sources = {s.id: s for s in sources if s.enabled}
    if not enabled_sources:
        return []

    lexical_hits, query_vec = await asyncio.gather(
        db.search_notebook_chunks_lexical(
            notebook_id,
            query,
            limit=max(20, settings.memory_top_k * 4),
        ),
        fetch_query_embedding(
            query=query,
            db=db,
            settings=settings,
            http_client=http_client,
        ),
    )
    lexical_ranks: dict[int, int] = {}
    candidates: dict[int, NotebookChunkRecord] = {}
    for idx, (chunk, _score) in enumerate(lexical_hits):
        if chunk.source_id in enabled_sources:
            candidates[chunk.id] = chunk
            lexical_ranks[chunk.id] = idx + 1

    semantic_ranks: dict[int, int] = {}
    if query_vec is not None:
        vec_hits = await db.search_notebook_chunks_vector(
            notebook_id,
            query_vec,
            limit=max(20, settings.memory_top_k * 4),
        )
        rank_counter = 1
        for chunk, sim in vec_hits:
            if chunk.source_id in enabled_sources and sim >= 0.25:
                candidates[chunk.id] = chunk
                semantic_ranks[chunk.id] = rank_counter
                rank_counter += 1

    if not candidates:
        # Broad-query fallback: return the lead chunk of each enabled source
        all_chunks = await db.list_notebook_chunks(notebook_id)
        seen_src: set[int] = set()
        fallback_chunks: list[NotebookChunkRecord] = []
        for ch in all_chunks:
            if ch.source_id in enabled_sources and ch.source_id not in seen_src:
                seen_src.add(ch.source_id)
                fallback_chunks.append(ch)
        top_chunks = fallback_chunks[: settings.memory_top_k]
    else:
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


_NOTEBOOK_SOURCES_PROMPT_HEADER = (
    "Notebook Sources (answer using these sources and cite them inline as [1], [2], etc.; "
    "use source_id=N when calling read_notebook_source or patch_notebook_source):\n"
)

_NOTEBOOK_FULL_SOURCES_PROMPT_HEADER = (
    "Notebook Sources (COMPLETE verbatim text with line numbers is already provided below; "
    "cite inline as [1], [2], etc.; use source_id=N and start_line/end_line, edits[], or "
    "replace_all=true when calling patch_notebook_source; do NOT call read_notebook_source "
    "for sources already shown in full below):\n"
)


def _number_source_lines(content: str) -> str:
    """Prefix each source line with its 1-based line number for direct line-range patching."""
    if not content:
        return ""
    return "\n".join(
        f"{idx}: {line}" for idx, line in enumerate(content.splitlines(), start=1)
    )


def _format_full_sources_block(
    sources: list[NotebookSourceRecord],
) -> tuple[str, list[dict[str, Any]]]:
    """Format complete enabled Notebook sources with line numbers for full-context mode."""
    if not sources:
        return "", []
    blocks: list[str] = []
    sources_meta: list[dict[str, Any]] = []
    for idx, src in enumerate(sources, start=1):
        blocks.append(
            f"[{idx}] {src.title} (source_id={src.id})\n{_number_source_lines(src.content)}"
        )
        sources_meta.append(
            {
                "index": idx,
                "title": src.title,
                "source_id": src.id,
                "snippet": src.content[:240],
                "full_context": True,
            }
        )
    prompt = _NOTEBOOK_FULL_SOURCES_PROMPT_HEADER + "\n\n".join(blocks)
    return prompt, sources_meta


async def select_notebook_prompt_context(
    *,
    db: DatabaseProtocol,
    notebook_id: int,
    query: str,
    context_length: int,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Adaptively inject full sources when within context budget, or fall back to Hybrid RRF."""
    enabled_sources = [
        s for s in await db.list_notebook_sources(notebook_id) if s.enabled
    ]
    if not enabled_sources:
        return "", []
    total_tokens = sum(
        s.token_count or _estimate_chunk_tokens(s.content) for s in enabled_sources
    )
    full_cap = settings.notebook_full_context_max_tokens
    full_budget = (
        min(max(512, int(context_length * 0.45)), full_cap) if full_cap > 0 else 0
    )
    if full_cap > 0 and context_length >= 1024 and total_tokens <= full_budget:
        return _format_full_sources_block(enabled_sources)
    chunks = await select_notebook_context(
        db=db,
        notebook_id=notebook_id,
        query=query,
        settings=settings,
        http_client=http_client,
        enabled_sources={s.id: s for s in enabled_sources},
    )
    return format_notebook_prompt_block(chunks)


async def select_notebook_studio_context(
    *,
    db: DatabaseProtocol,
    notebook_id: int,
    context_length: int,
    settings: Settings,
    enabled_sources: list[NotebookSourceRecord] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Select full sources or balanced per-source chunks for Studio briefings."""
    resolved_sources = (
        [s for s in await db.list_notebook_sources(notebook_id) if s.enabled]
        if enabled_sources is None
        else [s for s in enabled_sources if s.enabled]
    )
    if not resolved_sources:
        return "", []
    total_tokens = sum(
        s.token_count or _estimate_chunk_tokens(s.content) for s in resolved_sources
    )
    studio_budget = max(1024, int(context_length * 0.55))
    if total_tokens <= studio_budget:
        return _format_full_sources_block(resolved_sources)

    all_chunks = await db.list_notebook_chunks(notebook_id)
    by_source: dict[int, list[NotebookChunkRecord]] = {}
    for ch in all_chunks:
        by_source.setdefault(ch.source_id, []).append(ch)
    ordered_buckets = [by_source[s.id] for s in resolved_sources if s.id in by_source]
    balanced: list[NotebookChunkRecord] = []
    used_chars = 0
    max_chars = max(settings.memory_max_chars, studio_budget * 3)
    round_idx = 0
    while ordered_buckets:
        next_buckets: list[list[NotebookChunkRecord]] = []
        for bucket in ordered_buckets:
            if round_idx < len(bucket):
                ch = bucket[round_idx]
                ch_len = len(ch.title) + len(ch.content) + 16
                if balanced and used_chars + ch_len > max_chars:
                    next_buckets = []
                    break
                balanced.append(ch)
                used_chars += ch_len
                if round_idx + 1 < len(bucket):
                    next_buckets.append(bucket)
        ordered_buckets = next_buckets
        round_idx += 1
    return format_notebook_prompt_block(balanced)


def format_notebook_prompt_block(
    chunks: list[NotebookChunkRecord],
) -> tuple[str, list[dict[str, Any]]]:
    """Format retrieved Notebook chunks with [N] citation markers and UI metadata."""
    if not chunks:
        return "", []
    blocks: list[str] = []
    sources_meta: list[dict[str, Any]] = []
    for idx, chunk in enumerate(chunks, start=1):
        blocks.append(
            f"[{idx}] {chunk.title} (source_id={chunk.source_id})\n{chunk.content}"
        )
        sources_meta.append(
            {
                "index": idx,
                "title": chunk.title,
                "source_id": chunk.source_id,
                "snippet": chunk.content[:240],
            }
        )
    prompt = _NOTEBOOK_SOURCES_PROMPT_HEADER + "\n\n".join(blocks)
    return prompt, sources_meta


NOTEBOOK_SOURCE_LANGUAGE_MAP: dict[str, str] = {
    "markdown": "markdown",
    "md": "markdown",
    "rst": "restructuredtext",
    "json": "json",
    "yaml": "yaml",
    "yml": "yaml",
    "py": "python",
    "python": "python",
    "js": "javascript",
    "javascript": "javascript",
    "ts": "typescript",
    "typescript": "typescript",
    "html": "html",
    "css": "css",
    "sql": "sql",
    "sh": "shell",
    "bash": "shell",
    "txt": "plaintext",
    "text": "plaintext",
    "pdf": "plaintext",
}


def resolve_editor_language(source_type: str) -> str:
    """Map a Notebook source_type to its canonical Monaco editor language ID."""
    return NOTEBOOK_SOURCE_LANGUAGE_MAP.get(
        (source_type or "").strip().lower(), "plaintext"
    )


class SourceConflictError(LLMProxyError):
    """Raised when an optimistic-concurrency source save sees a stale content SHA-256."""

    def __init__(self, current_source: NotebookSourceRecord) -> None:
        self.current_source = current_source
        super().__init__(
            f"Source '{current_source.title}' was modified externally; reload or compare diffs."
        )


@dataclass(frozen=True)
class SavedNotebookSourceResult:
    """Outcome of a unified Notebook source save and conditional smart-reindex."""

    source: NotebookSourceRecord
    content_changed: bool
    reindexed: bool


async def save_notebook_source_and_reindex(
    *,
    db: DatabaseProtocol,
    app_state: Any,
    settings: Settings,
    notebook_id: int,
    source_id: int,
    title: str | None = None,
    content: str | None = None,
    enabled: bool | None = None,
    expected_sha256: str | None = None,
    actor: str = "system",
    record_audit: bool = True,
) -> SavedNotebookSourceResult | None:
    """Validate optimistic SHA-256, persist source changes, and reindex only on content change."""
    existing = await db.get_notebook_source(notebook_id, source_id)
    if existing is None:
        return None
    if (
        expected_sha256
        and existing.content_sha256
        and existing.content_sha256 != expected_sha256
    ):
        raise SourceConflictError(existing)

    content_changed = False
    if content is not None:
        normalized_content = content.strip()
        if not normalized_content:
            raise ValueError("Source title and content cannot be empty")
        new_sha = hashlib.sha256(normalized_content.encode("utf-8")).hexdigest()
        content_changed = new_sha != existing.content_sha256

    updated = await db.update_notebook_source(
        notebook_id,
        source_id,
        title=title,
        content=content,
        enabled=enabled,
    )
    if updated is None:
        return None

    reindexed = False
    if content_changed:
        reindexed = await maybe_enqueue_notebook_index(
            app_state,
            db,
            settings,
            notebook_id=notebook_id,
            source_id=updated.id,
        )
        updated = await db.get_notebook_source(notebook_id, updated.id) or updated

    if record_audit:
        await db.record_audit_event(
            actor=actor,
            action="notebook.source.update",
            target=f"{notebook_id}:{source_id}",
        )

    return SavedNotebookSourceResult(
        source=updated,
        content_changed=content_changed,
        reindexed=reindexed,
    )


async def sweep_failed_notebook_sources(
    *,
    db: DatabaseProtocol,
    power_manager: PowerManagerProtocol,
    http_client: httpx.AsyncClient,
    settings: Settings,
    limit: int = 20,
) -> int:
    """Retry bounded batch of failed notebook sources in background worker sweeps."""
    failed_pairs = await db.list_failed_notebook_sources(limit=limit)
    processed = 0
    for notebook_id, source_id in failed_pairs:
        try:
            await index_notebook_source_job(
                notebook_id,
                source_id,
                db=db,
                power_manager=power_manager,
                http_client=http_client,
                settings=settings,
            )
            processed += 1
        except Exception:  # pragma: no cover - defensive worker guard
            logger.exception(
                "Periodic retry failed for notebook_id=%s source_id=%s",
                notebook_id,
                source_id,
            )
    return processed

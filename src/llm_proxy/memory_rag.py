"""Hybrid lexical + semantic (RRF) memory retrieval for Phase 6 RAG."""

import logging
import math
from collections.abc import Sequence

import httpx

from llm_proxy.config import Settings
from llm_proxy.db import normalize_node_name
from llm_proxy.models import MemoryEntryRecord
from llm_proxy.protocols import DatabaseProtocol

logger = logging.getLogger(__name__)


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


async def select_memory_context(
    *,
    db: DatabaseProtocol,
    collection_names: list[str],
    query: str,
    settings: Settings,
    http_client: httpx.AsyncClient | None = None,
) -> list[MemoryEntryRecord]:
    """Select always-include and hybrid-matched memory entries within configured bounds."""
    if not collection_names:
        return []

    normalized_names: list[str] = []
    seen_names: set[str] = set()
    for raw in collection_names:
        try:
            norm = normalize_node_name(raw)
        except ValueError:
            continue
        if norm not in seen_names:
            seen_names.add(norm)
            normalized_names.append(norm)
    if not normalized_names:
        return []

    always_entries: list[MemoryEntryRecord] = []
    candidates: dict[int, MemoryEntryRecord] = {}
    for name in normalized_names:
        col = await db.get_memory_collection(name)
        if col is None or not col.enabled:
            continue
        for entry in await db.list_memory_entries(name):
            if entry.always_include:
                always_entries.append(entry)
            else:
                candidates[entry.id] = entry

    always_entries.sort(key=lambda e: (-e.priority, e.id))

    lexical_hits = await db.search_memory_entries_lexical(
        normalized_names,
        query,
        limit=max(20, settings.memory_top_k * 4),
    )
    lexical_ranks: dict[int, int] = {
        entry.id: idx + 1 for idx, (entry, _score) in enumerate(lexical_hits)
    }

    query_lower = query.lower()
    keyword_hits: list[tuple[int, int]] = []
    for entry_id, entry in candidates.items():
        hits = sum(1 for kw in entry.keywords if kw and kw.lower() in query_lower)
        if hits > 0:
            keyword_hits.append((entry_id, hits))
    keyword_hits.sort(key=lambda item: (-item[1], item[0]))
    keyword_ranks: dict[int, int] = {
        entry_id: idx + 1 for idx, (entry_id, _hits) in enumerate(keyword_hits)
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
        for entry_id, entry in candidates.items():
            if entry.embedding:
                sim = cosine_similarity(query_vec, entry.embedding)
                if sim >= 0.25:
                    sim_scores.append((entry_id, sim))
        sim_scores.sort(key=lambda item: (-item[1], item[0]))
        semantic_ranks = {
            entry_id: idx + 1 for idx, (entry_id, _sim) in enumerate(sim_scores)
        }

    scored_candidates: list[tuple[MemoryEntryRecord, float]] = []
    for entry_id, entry in candidates.items():
        ranks = [
            lexical_ranks.get(entry_id),
            keyword_ranks.get(entry_id),
            semantic_ranks.get(entry_id),
        ]
        if any(r is not None for r in ranks):
            scored_candidates.append((entry, compute_rrf_score(ranks)))

    scored_candidates.sort(key=lambda item: (-item[1], -item[0].priority, item[0].id))
    top_rag = [entry for entry, _score in scored_candidates[: settings.memory_top_k]]

    selected: list[MemoryEntryRecord] = []
    used_chars = 0
    for entry in [*always_entries, *top_rag]:
        entry_len = len(entry.title) + len(entry.content) + 16
        if selected and used_chars + entry_len > settings.memory_max_chars:
            break
        selected.append(entry)
        used_chars += entry_len
    return selected

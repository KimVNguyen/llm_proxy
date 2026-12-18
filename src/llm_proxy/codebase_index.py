"""Symbol-aware codebase chunking and hybrid search for Workspace Code RAG (S4.5)."""

from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass

from llm_proxy.rag_core import cosine_similarity, reciprocal_rank_fusion

_WORD_RE = re.compile(r"[A-Za-z0-9_]{2,}")


@dataclass(frozen=True)
class CodeChunk:
    """Single indexed code chunk with file path, symbol name, and line range."""

    chunk_id: str
    file_path: str
    symbol_name: str
    start_line: int
    end_line: int
    content: str
    content_sha256: str
    embedding: list[float] | None = None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chunk_source_file(
    file_path: str, content: str, *, fallback_window_lines: int = 60
) -> list[CodeChunk]:
    """Chunk a source file by top-level Python AST definitions or fixed line windows."""
    lines = content.splitlines()
    if not lines:
        return []
    chunks: list[CodeChunk] = []

    if file_path.endswith(".py"):
        try:
            tree = ast.parse(content)
            for node in tree.body:
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    start = getattr(node, "lineno", 1)
                    end = getattr(node, "end_lineno", start)
                    snippet = "\n".join(lines[start - 1 : end])
                    chunks.append(
                        CodeChunk(
                            chunk_id=f"{file_path}:{start}-{end}",
                            file_path=file_path,
                            symbol_name=node.name,
                            start_line=start,
                            end_line=end,
                            content=snippet,
                            content_sha256=_sha256(snippet),
                        )
                    )
            if chunks:
                return chunks
        except SyntaxError:
            pass

    # Fallback line-window chunking for JS/TS/HTML/Markdown/invalid Python.
    step = max(20, fallback_window_lines)
    for start_idx in range(0, len(lines), step):
        end_idx = min(len(lines), start_idx + step)
        snippet = "\n".join(lines[start_idx:end_idx])
        chunks.append(
            CodeChunk(
                chunk_id=f"{file_path}:{start_idx + 1}-{end_idx}",
                file_path=file_path,
                symbol_name="",
                start_line=start_idx + 1,
                end_line=end_idx,
                content=snippet,
                content_sha256=_sha256(snippet),
            )
        )
    return chunks


def search_chunks_in_memory(
    chunks: list[CodeChunk],
    *,
    query: str,
    query_embedding: list[float] | None = None,
    top_k: int = 5,
) -> list[CodeChunk]:
    """Rank code chunks via keyword overlap + optional vector similarity fused with RRF."""
    if not chunks or not query.strip():
        return []
    q_tokens = {tok.lower() for tok in _WORD_RE.findall(query)}
    by_id = {c.chunk_id: c for c in chunks}

    kw_scored: list[tuple[float, str]] = []
    for c in chunks:
        hay = f"{c.file_path} {c.symbol_name} {c.content}".lower()
        hits = sum(1 for tok in q_tokens if tok in hay)
        if hits > 0:
            # Slight boost when query matches symbol_name directly.
            sym_boost = 2.0 if c.symbol_name and c.symbol_name.lower() in q_tokens else 0.0
            kw_scored.append((hits + sym_boost, c.chunk_id))
    kw_scored.sort(key=lambda pair: (-pair[0], pair[1]))
    ranked_lists: list[list[str]] = [[cid for _, cid in kw_scored]]

    if query_embedding:
        vec_scored: list[tuple[float, str]] = []
        for c in chunks:
            if c.embedding:
                sim = cosine_similarity(query_embedding, c.embedding)
                if sim > 0.0:
                    vec_scored.append((sim, c.chunk_id))
        vec_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        if vec_scored:
            ranked_lists.append([cid for _, cid in vec_scored])

    fused_ids = reciprocal_rank_fusion(ranked_lists)
    return [by_id[cid] for cid in fused_ids[: max(1, top_k)] if cid in by_id]

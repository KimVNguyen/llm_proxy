"""Unit tests for Epic 4: Git shadow checkpoints, LSP diagnostics bridge, and shared Codebase RAG."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from llm_proxy.codebase_index import chunk_source_file, search_chunks_in_memory
from llm_proxy.rag_core import cosine_similarity, reciprocal_rank_fusion
from llm_proxy.sandbox.git_checkpoints import (
    create_checkpoint,
    list_checkpoints,
    prune_checkpoints,
    restore_checkpoint,
)
from llm_proxy.sandbox.lsp_bridge import collect_diagnostics


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def test_git_shadow_checkpoint_create_restore_and_prune(tmp_path: Path) -> None:
    """S4.2: Shadow-ref checkpoints snapshot working tree, restore cleanly, and prune old refs."""
    _init_git_repo(tmp_path)
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    cp1 = create_checkpoint(tmp_path, label="before-edit")
    assert cp1.ref.startswith("refs/llm_proxy/checkpoints/")

    # Mutate file after checkpoint
    (tmp_path / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    cp2 = create_checkpoint(tmp_path, label="after-edit")
    assert len(list_checkpoints(tmp_path)) == 2

    # Restore cp1
    restore_checkpoint(tmp_path, cp1.ref)
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"

    # Prune keeping only 1 checkpoint
    pruned = prune_checkpoints(tmp_path, keep_last=1)
    assert pruned == 1
    remaining = list_checkpoints(tmp_path)
    assert len(remaining) == 1
    assert remaining[0].ref == cp2.ref


def test_non_git_workspace_checkpoint_fallback(tmp_path: Path) -> None:
    """S4.2: Non-git workspaces fall back to snapshot copies under .llm_proxy_checkpoints."""
    (tmp_path / "hello.txt").write_text("v1\n", encoding="utf-8")
    cp = create_checkpoint(tmp_path, label="non-git")
    assert cp.kind == "snapshot"
    (tmp_path / "hello.txt").write_text("v2\n", encoding="utf-8")
    restore_checkpoint(tmp_path, cp.ref)
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "v1\n"


@pytest.mark.asyncio
async def test_lsp_bridge_collects_ruff_diagnostics(tmp_path: Path) -> None:
    """S4.3: collect_diagnostics runs ruff JSON output and returns structured DiagnosticItems."""
    (tmp_path / "bad.py").write_text("import os\n\nx = 1\n", encoding="utf-8")
    diags = await collect_diagnostics(tmp_path, paths=["bad.py"])
    assert any(d.path.endswith("bad.py") and d.code == "F401" for d in diags)


def test_rag_core_rrf_and_codebase_chunking() -> None:
    """S4.4/S4.5: Shared RRF fusion + cosine similarity + Python symbol-aware code chunking."""
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)

    fused = reciprocal_rank_fusion([["a", "b", "c"], ["b", "a", "d"]], k=60)
    assert set(fused[:2]) == {"a", "b"}

    code = (
        "def alpha(x: int) -> int:\n"
        "    return x + 1\n\n"
        "class BetaService:\n"
        "    def run(self) -> str:\n"
        "        return 'ok'\n"
    )
    chunks = chunk_source_file("src/demo.py", code)
    assert len(chunks) >= 2
    assert any(c.symbol_name == "alpha" for c in chunks)
    assert any(c.symbol_name == "BetaService" for c in chunks)

    hits = search_chunks_in_memory(chunks, query="BetaService run", top_k=2)
    assert hits and hits[0].symbol_name == "BetaService"

"""Notebook-scoped search, source/note read/save, and diff-preview/patch tools."""

from typing import Any

import httpx

from llm_proxy.config import Settings
from llm_proxy.models import (
    NotebookNoteCreateRequest,
    NotebookSourceCreateRequest,
    NotebookSourceType,
)
from llm_proxy.notebooks_rag import (
    format_notebook_prompt_block,
    select_notebook_context,
)
from llm_proxy.protocols import DatabaseProtocol
from llm_proxy.ui.patch_engine import (
    _build_unified_diff,
    _format_fallback_diff,
    _is_title_only_rename,
    _resolve_multi_text_patch,
)
from llm_proxy.ui.workspace_tools import _MAX_OUTPUT_CHARS, _MAX_READ_LINES


async def search_notebook_tool(
    db: DatabaseProtocol,
    notebook_id: int,
    query: str,
    *,
    settings: Settings,
    http_client: httpx.AsyncClient,
) -> str:
    """Search checked sources inside the active Notebook using Hybrid RRF."""
    chunks = await select_notebook_context(
        db=db,
        notebook_id=notebook_id,
        query=query,
        settings=settings,
        http_client=http_client,
    )
    prompt_block, _meta = format_notebook_prompt_block(chunks)
    return prompt_block or "(no matching passages in enabled sources)"


async def save_notebook_note_tool(
    db: DatabaseProtocol,
    notebook_id: int,
    title: str,
    content: str,
) -> str:
    """Save a pinned note inside the active Notebook's Notes & Studio pane."""
    saved = await db.add_notebook_note(
        notebook_id,
        NotebookNoteCreateRequest(
            title=title.strip() or "Agent Note",
            content=content,
            note_type="note",
        ),
    )
    return f"Saved note #{saved.id}: '{saved.title}'"


async def save_notebook_source_tool(
    db: DatabaseProtocol,
    notebook_id: int,
    title: str,
    content: str,
    *,
    source_type: NotebookSourceType = "markdown",
) -> str:
    """Save a new searchable document into the active Notebook's Sources pane."""
    resolved_type: NotebookSourceType = (
        source_type if source_type in {"text", "markdown"} else "markdown"
    )
    saved = await db.add_notebook_source(
        notebook_id,
        NotebookSourceCreateRequest(
            title=(title.strip() or "Agent Source")[:120],
            content=content,
            source_type=resolved_type,
            enabled=True,
        ),
    )
    return f"Saved source #{saved.id}: '{saved.title}' ({saved.chunk_count} chunks)"


async def list_notebook_sources_tool(db: DatabaseProtocol, notebook_id: int) -> str:
    """List sources inside the active Notebook with IDs, titles, types, and token counts."""
    sources = await db.list_notebook_sources(notebook_id)
    if not sources:
        return "(no sources in this notebook)"
    lines = [
        f"- #{s.id}: {s.title} [{s.source_type}] "
        f"({'enabled' if s.enabled else 'disabled'}, ~{s.token_count} tok, {s.chunk_count} chunks)"
        for s in sources
    ]
    return "\n".join(lines)


def _format_numbered_lines(
    title: str,
    item_label: str,
    content: str,
    *,
    start_line: int = 1,
    end_line: int = 250,
) -> str:
    """Format a bounded numbered line slice with a descriptive header."""
    lines = content.splitlines()
    start = max(1, start_line)
    end = min(len(lines), max(start, min(end_line, start + _MAX_READ_LINES - 1)))
    numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1)]
    header = f"# {title} ({item_label}, lines {start}-{end} of {len(lines)})\n"
    out = header + "\n".join(numbered)
    if len(out) > _MAX_OUTPUT_CHARS:
        return out[:_MAX_OUTPUT_CHARS] + "\n... (truncated)"
    return out


async def _format_available_sources(db: DatabaseProtocol, notebook_id: int) -> str:
    """Return a compact list of existing Notebook source IDs and titles for error recovery."""
    sources = await db.list_notebook_sources(notebook_id)
    if not sources:
        return "notebook has no sources"
    summary = ", ".join(f"#{s.id} '{s.title}'" for s in sources[:10])
    if len(sources) > 10:
        summary += f", ... (+{len(sources) - 10} more)"
    return f"available: {summary}"


async def read_notebook_source_tool(
    db: DatabaseProtocol,
    notebook_id: int,
    source_id: int,
    *,
    start_line: int = 1,
    end_line: int = 250,
) -> str:
    """Read bounded line ranges from a Notebook source with line numbers."""
    source = await db.get_notebook_source(notebook_id, source_id)
    if source is None:
        avail = await _format_available_sources(db, notebook_id)
        raise ValueError(f"Notebook source #{source_id} not found ({avail})")
    return _format_numbered_lines(
        source.title,
        f"source #{source.id}",
        source.content,
        start_line=start_line,
        end_line=end_line,
    )


async def list_notebook_notes_tool(
    db: DatabaseProtocol,
    notebook_id: int,
    *,
    query: str = "",
) -> str:
    """List or filter saved notes inside the active Notebook with IDs, titles, and types."""
    notes = await db.list_notebook_notes(notebook_id)
    if not notes:
        return "(no notes in this notebook)"
    needle = query.strip().lower()
    if needle:
        notes = [
            n for n in notes if needle in n.title.lower() or needle in n.content.lower()
        ]
        if not notes:
            return f"(no notes matching '{query.strip()}')"
    lines = [
        f"- #{n.id}: {n.title} [{n.note_type}] ({len(n.content)} chars, {len(n.content.splitlines())} lines)"
        for n in notes
    ]
    return "\n".join(lines)


async def read_notebook_note_tool(
    db: DatabaseProtocol,
    notebook_id: int,
    note_id: int,
    *,
    start_line: int = 1,
    end_line: int = 250,
) -> str:
    """Read bounded numbered lines from a saved Notebook note by note_id."""
    notes = await db.list_notebook_notes(notebook_id)
    note = next((n for n in notes if n.id == note_id), None)
    if note is None:
        raise ValueError(f"Notebook note #{note_id} not found")
    return _format_numbered_lines(
        note.title,
        f"note #{note.id}",
        note.content,
        start_line=start_line,
        end_line=end_line,
    )


def _count_diff_stats(diff_txt: str) -> tuple[int, int]:
    """Count added and removed lines in a unified diff string."""
    additions = 0
    deletions = 0
    for line in diff_txt.splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith("+"):
            additions += 1
        elif line.startswith("-"):
            deletions += 1
    return additions, deletions


async def prepare_notebook_source_patch_with_meta(
    db: DatabaseProtocol,
    notebook_id: int,
    source_id: int,
    *,
    old_text: str = "",
    new_text: str = "",
    new_title: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> tuple[str | None, str, dict[str, Any] | None]:
    """Validate, preview, and compute Copilot inline-diff metadata in a single DB read."""
    source = await db.get_notebook_source(notebook_id, source_id)
    cleaned_title = new_title.strip()[:120] if new_title and new_title.strip() else None
    if source is None:
        avail = await _format_available_sources(db, notebook_id)
        header = f"Source #{source_id} (not found) — {avail}"
        if cleaned_title:
            header += f" -> {cleaned_title}"
        return (
            None,
            _format_fallback_diff(
                header, old_text=old_text, new_text=new_text, edits=edits
            ),
            None,
        )
    target_title = cleaned_title or source.title
    if _is_title_only_rename(
        cleaned_title,
        old_text=old_text,
        new_text=new_text,
        start_line=start_line,
        end_line=end_line,
        edits=edits,
        replace_all=replace_all,
    ):
        meta = {
            "notebook_id": notebook_id,
            "source_id": source.id,
            "source_title": target_title,
            "original_content": source.content,
            "proposed_content": source.content,
            "additions": 0,
            "deletions": 0,
        }
        return (
            None,
            f"Rename source #{source_id}: {source.title} -> {target_title}",
            meta,
        )
    try:
        updated_content, _ = _resolve_multi_text_patch(
            source.content,
            edits=edits,
            old_text=old_text,
            new_text=new_text,
            start_line=start_line,
            end_line=end_line,
            replace_all=replace_all,
        )
    except (ValueError, TypeError) as exc:
        header = f"Source #{source_id}: {source.title}"
        if target_title != source.title:
            header += f" -> {target_title}"
        return (
            str(exc),
            _format_fallback_diff(
                header, old_text=old_text, new_text=new_text, edits=edits
            ),
            None,
        )
    diff_txt = _build_unified_diff(
        source.content,
        updated_content,
        fromfile=f"a/{source.title}",
        tofile=f"b/{target_title}",
    )
    preview = diff_txt or f"{source.title} -> {target_title}"
    if not updated_content.strip():
        return "Resulting source content cannot be empty.", preview, None
    additions, deletions = _count_diff_stats(diff_txt)
    meta = {
        "notebook_id": notebook_id,
        "source_id": source.id,
        "source_title": target_title,
        "original_content": source.content,
        "proposed_content": updated_content,
        "additions": additions,
        "deletions": deletions,
    }
    return None, preview, meta


async def prepare_notebook_source_patch(
    db: DatabaseProtocol,
    notebook_id: int,
    source_id: int,
    *,
    old_text: str = "",
    new_text: str = "",
    new_title: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> tuple[str | None, str]:
    """Validate and preview a Notebook source patch in one DB read, returning (error, preview)."""
    err, preview, _ = await prepare_notebook_source_patch_with_meta(
        db,
        notebook_id,
        source_id,
        old_text=old_text,
        new_text=new_text,
        new_title=new_title,
        start_line=start_line,
        end_line=end_line,
        edits=edits,
        replace_all=replace_all,
    )
    return err, preview


async def prepare_notebook_source_diff_meta(
    db: DatabaseProtocol,
    notebook_id: int,
    source_id: int,
    *,
    old_text: str = "",
    new_text: str = "",
    new_title: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> dict[str, Any] | None:
    """Compute structured before/after content and +/- line stats for Copilot-style inline Monaco diff."""
    err, _, meta = await prepare_notebook_source_patch_with_meta(
        db,
        notebook_id,
        source_id,
        old_text=old_text,
        new_text=new_text,
        new_title=new_title,
        start_line=start_line,
        end_line=end_line,
        edits=edits,
        replace_all=replace_all,
    )
    return None if err else meta


async def preview_notebook_source_patch(
    db: DatabaseProtocol,
    notebook_id: int,
    source_id: int,
    *,
    old_text: str = "",
    new_text: str = "",
    new_title: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> str:
    """Build a complete unified diff preview for a single, full-replace, rename, or batched Notebook patch."""
    _err, preview = await prepare_notebook_source_patch(
        db,
        notebook_id,
        source_id,
        old_text=old_text,
        new_text=new_text,
        new_title=new_title,
        start_line=start_line,
        end_line=end_line,
        edits=edits,
        replace_all=replace_all,
    )
    return preview


async def prevalidate_notebook_source_patch(
    db: DatabaseProtocol,
    notebook_id: int,
    source_id: int,
    *,
    old_text: str = "",
    new_text: str = "",
    new_title: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> str | None:
    """Validate an existing Notebook source patch before asking the user for approval."""
    err, _preview = await prepare_notebook_source_patch(
        db,
        notebook_id,
        source_id,
        old_text=old_text,
        new_text=new_text,
        new_title=new_title,
        start_line=start_line,
        end_line=end_line,
        edits=edits,
        replace_all=replace_all,
    )
    return err


async def patch_notebook_source_tool(
    db: DatabaseProtocol,
    notebook_id: int,
    source_id: int,
    *,
    old_text: str = "",
    new_text: str = "",
    new_title: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> str:
    """Apply a full-replace, rename, line-range, tolerant, or batched patch to a Notebook source."""
    source = await db.get_notebook_source(notebook_id, source_id)
    if source is None:
        avail = await _format_available_sources(db, notebook_id)
        raise ValueError(f"Notebook source #{source_id} not found ({avail})")
    updated_title = new_title.strip()[:120] if new_title and new_title.strip() else None
    if _is_title_only_rename(
        updated_title,
        old_text=old_text,
        new_text=new_text,
        start_line=start_line,
        end_line=end_line,
        edits=edits,
        replace_all=replace_all,
    ):
        updated_content = source.content
        strategy = "rename"
    else:
        updated_content, strategy = _resolve_multi_text_patch(
            source.content,
            edits=edits,
            old_text=old_text,
            new_text=new_text,
            start_line=start_line,
            end_line=end_line,
            replace_all=replace_all,
        )
    updated = await db.update_notebook_source(
        notebook_id,
        source_id,
        title=updated_title,
        content=updated_content,
    )
    if updated is None:
        avail = await _format_available_sources(db, notebook_id)
        raise ValueError(f"Notebook source #{source_id} not found ({avail})")
    return (
        f"Patched source #{updated.id} '{updated.title}' via {strategy} "
        f"({updated.chunk_count} chunks)"
    )


async def _resolve_last_assistant_message_content(
    db: DatabaseProtocol,
    conversation_id: int | None,
    exclude_message_id: int | None,
) -> str:
    """Return the most recent non-failed assistant reply in the conversation."""
    if conversation_id is None:
        raise ValueError(
            "No active conversation available to copy the previous message from"
        )
    messages = await db.list_chat_messages(conversation_id)
    for msg in reversed(messages):
        if (
            msg.role == "assistant"
            and msg.id != exclude_message_id
            and msg.status != "failed"
            and msg.content.strip()
        ):
            return msg.content
    raise ValueError("No previous assistant message found in this conversation")


async def _resolve_notebook_save_content(
    args: dict[str, Any],
    *,
    db: DatabaseProtocol,
    conversation_id: int | None,
    exclude_message_id: int | None,
) -> str:
    """Resolve content from explicit args or by copying the previous assistant message."""
    if bool(args.get("use_last_assistant_message")):
        return await _resolve_last_assistant_message_content(
            db, conversation_id, exclude_message_id
        )
    content = str(args.get("content", ""))
    if not content.strip():
        raise ValueError(
            "Provide non-empty 'content' or set use_last_assistant_message=true"
        )
    return content

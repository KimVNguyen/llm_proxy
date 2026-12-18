"""Built-in Chat Harness tool registry and facade re-exporting workspace, web, and notebook tools."""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from llm_proxy.config import Settings
from llm_proxy.models import NotebookSourceType
from llm_proxy.protocols import DatabaseProtocol
from llm_proxy.ui.notebook_tools import (
    _format_available_sources,
    _format_numbered_lines,
    _resolve_last_assistant_message_content,
    _resolve_notebook_save_content,
    list_notebook_notes_tool,
    list_notebook_sources_tool,
    patch_notebook_source_tool,
    prepare_notebook_source_patch,
    prevalidate_notebook_source_patch,
    preview_notebook_source_patch,
    read_notebook_note_tool,
    read_notebook_source_tool,
    save_notebook_note_tool,
    save_notebook_source_tool,
    search_notebook_tool,
)
from llm_proxy.ui.patch_engine import (
    _apply_line_span,
    _build_unified_diff,
    _closest_line_hint,
    _find_blank_agnostic_matches,
    _find_contiguous_matches,
    _format_fallback_diff,
    _is_title_only_rename,
    _norm_typo_line,
    _resolve_multi_text_patch,
    _resolve_text_patch,
    _strip_line_number_prefixes,
    parse_optional_bool,
    parse_optional_int,
)
from llm_proxy.ui.web_tools import (
    _cache_web_search,
    _strip_tags,
    _TextExtractorParser,
    _validate_public_fetch_url,
    clear_web_search_cache,
    fetch_url,
    web_search,
)
from llm_proxy.ui.workspace_tools import (
    _IGNORED_DIRS,
    _MAX_OUTPUT_CHARS,
    _MAX_READ_LINES,
    _PROTECTED_EXTS,
    _PROTECTED_FILENAMES,
    _is_protected_path,
    _require_workspace_root,
    grep_search,
    list_files,
    patch_file,
    prepare_file_patch,
    prevalidate_file_patch,
    preview_file_patch,
    preview_file_write,
    read_file,
    resolve_workspace_path,
    run_terminal_command,
    write_file,
)

__all__ = [
    "_IGNORED_DIRS",
    "_MAX_OUTPUT_CHARS",
    "_MAX_READ_LINES",
    "_PROTECTED_EXTS",
    "_PROTECTED_FILENAMES",
    "_TextExtractorParser",
    "_apply_line_span",
    "_build_unified_diff",
    "_cache_web_search",
    "_closest_line_hint",
    "_find_blank_agnostic_matches",
    "_find_contiguous_matches",
    "_format_available_sources",
    "_format_fallback_diff",
    "_format_numbered_lines",
    "_is_protected_path",
    "_is_title_only_rename",
    "_norm_typo_line",
    "_require_workspace_root",
    "_resolve_last_assistant_message_content",
    "_resolve_multi_text_patch",
    "_resolve_notebook_save_content",
    "_resolve_text_patch",
    "_strip_line_number_prefixes",
    "_strip_tags",
    "_validate_public_fetch_url",
    "available_builtin_tool_options",
    "build_openai_builtin_tools",
    "clear_web_search_cache",
    "fetch_url",
    "grep_search",
    "list_files",
    "list_notebook_notes_tool",
    "list_notebook_sources_tool",
    "parse_optional_bool",
    "parse_optional_int",
    "patch_file",
    "patch_notebook_source_tool",
    "prepare_file_patch",
    "prepare_notebook_source_patch",
    "prevalidate_file_patch",
    "prevalidate_notebook_source_patch",
    "preview_file_patch",
    "preview_file_write",
    "preview_notebook_source_patch",
    "read_file",
    "read_notebook_note_tool",
    "read_notebook_source_tool",
    "resolve_workspace_path",
    "run_terminal_command",
    "save_notebook_note_tool",
    "save_notebook_source_tool",
    "search_notebook_tool",
    "web_search",
    "write_file",
]


def available_builtin_tool_options(settings: Settings) -> list[dict[str, str]]:
    """Return UI checkbox options for built-in Harness tools enabled in Settings."""
    options: list[dict[str, str]] = []
    if settings.agent_workspace_root.strip():
        options.append({"id": "files", "label": "Files & Patch"})
        if settings.agent_allow_terminal:
            options.append({"id": "terminal", "label": "Terminal"})
    if settings.web_search_provider != "none":
        options.append({"id": "web", "label": "Web Search & Fetch"})
    return options


def _fn_schema(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def build_openai_builtin_tools(
    enabled_groups: list[str] | None,
    *,
    settings: Settings,
    db: DatabaseProtocol,
    http_client: httpx.AsyncClient,
    actor: str = "ui",
    notebook_id: int | None = None,
    conversation_id: int | None = None,
    exclude_message_id: int | None = None,
    full_notebook_sources_loaded: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Callable[[dict[str, Any]], Awaitable[str]]]]:
    """Build OpenAI function schemas and async handlers for selected built-in Harness tools."""
    groups = {g.strip().lower() for g in (enabled_groups or []) if g.strip()}
    if notebook_id is not None:
        groups.add("notebook")
    if not groups:
        return [], {}

    schemas: list[dict[str, Any]] = []
    handlers: dict[str, Callable[[dict[str, Any]], Awaitable[str]]] = {}
    ws_root = settings.agent_workspace_root.strip()

    if "files" in groups and ws_root:
        schemas.extend(
            [
                _fn_schema(
                    "list_files",
                    "List files inside the configured workspace.",
                    {"path": {"type": "string"}, "glob": {"type": "string"}},
                    [],
                ),
                _fn_schema(
                    "grep_search",
                    "Search workspace text files using a regex pattern.",
                    {"pattern": {"type": "string"}, "path": {"type": "string"}},
                    ["pattern"],
                ),
                _fn_schema(
                    "read_file",
                    "Read numbered lines from a workspace file.",
                    {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    ["path"],
                ),
                _fn_schema(
                    "patch_file",
                    "Patch a workspace file via: (1) full replacement (replace_all=true + new_text), (2) line-range (start_line + end_line + new_text), (3) text match (old_text + new_text), or (4) atomic batch (edits=[...]).",
                    {
                        "path": {
                            "type": "string",
                            "description": "Relative file path inside the workspace.",
                        },
                        "replace_all": {
                            "type": "boolean",
                            "description": "Set true to replace the entire file with new_text without old_text or line numbers.",
                        },
                        "start_line": {
                            "type": "integer",
                            "description": "1-based start line (required for line-range patches unless replace_all=true or old_text is set).",
                        },
                        "end_line": {
                            "type": "integer",
                            "description": "1-based inclusive end line (clamped to EOF; defaults to start_line).",
                        },
                        "old_text": {
                            "type": "string",
                            "description": "Existing text block to match uniquely when not using replace_all or pure line ranges.",
                        },
                        "new_text": {
                            "type": "string",
                            "description": "Replacement text for single-hunk or full-file edits.",
                        },
                        "edits": {
                            "type": "array",
                            "description": "Multiple non-overlapping edits applied atomically in one call.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "start_line": {"type": "integer"},
                                    "end_line": {"type": "integer"},
                                    "old_text": {"type": "string"},
                                    "new_text": {"type": "string"},
                                },
                                "required": ["new_text"],
                            },
                        },
                    },
                    ["path"],
                ),
                _fn_schema(
                    "write_file",
                    "Create or overwrite a UTF-8 file inside the workspace.",
                    {"path": {"type": "string"}, "content": {"type": "string"}},
                    ["path", "content"],
                ),
            ]
        )

        async def _list(args: dict[str, Any]) -> str:
            return list_files(
                ws_root,
                str(args.get("path", ".")),
                glob_pattern=str(args.get("glob", "*")),
            )

        async def _grep(args: dict[str, Any]) -> str:
            return grep_search(
                ws_root, str(args.get("pattern", "")), str(args.get("path", "."))
            )

        async def _read(args: dict[str, Any]) -> str:
            return read_file(
                ws_root,
                str(args.get("path", "")),
                start_line=int(args.get("start_line", 1)),
                end_line=int(args.get("end_line", 250)),
            )

        async def _patch(args: dict[str, Any]) -> str:
            target_path = str(args.get("path", ""))
            raw_edits = (
                args.get("edits")
                if "edits" in args and args["edits"] is not None
                else None
            )
            out = patch_file(
                ws_root,
                target_path,
                str(args.get("old_text", "") or ""),
                str(args.get("new_text", "") or ""),
                start_line=parse_optional_int(args.get("start_line")),
                end_line=parse_optional_int(args.get("end_line")),
                edits=raw_edits,
                replace_all=parse_optional_bool(args.get("replace_all")),
            )
            await db.record_audit_event(
                actor=actor,
                action="tool.patch_file",
                target=target_path[:120],
            )
            return out

        async def _write(args: dict[str, Any]) -> str:
            target_path = str(args.get("path", ""))
            out = write_file(ws_root, target_path, str(args.get("content", "")))
            await db.record_audit_event(
                actor=actor,
                action="tool.write_file",
                target=target_path[:120],
            )
            return out

        handlers["list_files"] = _list
        handlers["grep_search"] = _grep
        handlers["read_file"] = _read
        handlers["patch_file"] = _patch
        handlers["write_file"] = _write

    if "terminal" in groups and ws_root and settings.agent_allow_terminal:
        schemas.append(
            _fn_schema(
                "run_command",
                "Run a shell command inside the workspace with scrubbed environment variables.",
                {"command": {"type": "string"}},
                ["command"],
            )
        )

        async def _run_cmd(args: dict[str, Any]) -> str:
            cmd = str(args.get("command", ""))
            out = await run_terminal_command(
                ws_root,
                cmd,
                timeout_seconds=settings.agent_command_timeout_seconds,
            )
            await db.record_audit_event(
                actor=actor,
                action="tool.run_command",
                target=cmd.strip()[:120],
            )
            return out

        handlers["run_command"] = _run_cmd

    if "web" in groups and settings.web_search_provider != "none":
        schemas.extend(
            [
                _fn_schema(
                    "web_search",
                    "Search the web and return top results with URLs and snippets.",
                    {"query": {"type": "string"}, "limit": {"type": "integer"}},
                    ["query"],
                ),
                _fn_schema(
                    "fetch_url",
                    "Fetch a public HTTP(S) page and extract clean readable text.",
                    {"url": {"type": "string"}},
                    ["url"],
                ),
            ]
        )

        async def _web_search(args: dict[str, Any]) -> str:
            return await web_search(
                str(args.get("query", "")),
                limit=int(args.get("limit", 5)),
                settings=settings,
                http_client=http_client,
            )

        async def _fetch_url(args: dict[str, Any]) -> str:
            return await fetch_url(str(args.get("url", "")), http_client=http_client)

        handlers["web_search"] = _web_search
        handlers["fetch_url"] = _fetch_url

    if "notebook" in groups and notebook_id is not None:
        nb_id = notebook_id
        if not full_notebook_sources_loaded:
            schemas.append(
                _fn_schema(
                    "search_notebook",
                    "Search checked sources inside the current Notebook.",
                    {"query": {"type": "string"}},
                    ["query"],
                )
            )
        schemas.extend(
            [
                _fn_schema(
                    "save_notebook_note",
                    "Save a pinned note into the Notebook Notes & Studio pane. When saving your previous long response/chapter/story, set use_last_assistant_message=true and omit content to avoid JSON escaping errors.",
                    {
                        "title": {"type": "string"},
                        "content": {
                            "type": "string",
                            "description": "Note text (omit when use_last_assistant_message=true).",
                        },
                        "use_last_assistant_message": {
                            "type": "boolean",
                            "description": "Copy the full verbatim text of your previous assistant message in this chat instead of retyping it.",
                        },
                    },
                    ["title"],
                ),
                _fn_schema(
                    "save_notebook_source",
                    "Save a new searchable document into the Notebook Sources pane. When saving your previous long response/chapter/story, set use_last_assistant_message=true and omit content to avoid JSON escaping errors.",
                    {
                        "title": {"type": "string"},
                        "content": {
                            "type": "string",
                            "description": "Document text (omit when use_last_assistant_message=true).",
                        },
                        "use_last_assistant_message": {
                            "type": "boolean",
                            "description": "Copy the full verbatim text of your previous assistant message in this chat instead of retyping it.",
                        },
                        "source_type": {"type": "string", "enum": ["markdown", "text"]},
                    },
                    ["title"],
                ),
                _fn_schema(
                    "list_notebook_sources",
                    "List sources in the current Notebook with their IDs, titles, and token counts.",
                    {},
                    [],
                ),
            ]
        )
        if not full_notebook_sources_loaded:
            schemas.append(
                _fn_schema(
                    "read_notebook_source",
                    "Read numbered lines from a Notebook source by its database source_id (from list_notebook_sources or (source_id=N), NOT the [1] citation index).",
                    {
                        "source_id": {"type": "integer"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    ["source_id"],
                )
            )
        schemas.extend(
            [
                _fn_schema(
                    "list_notebook_notes",
                    "List saved notes in the current Notebook (optionally filtered by query) with IDs, titles, and types.",
                    {"query": {"type": "string"}},
                    [],
                ),
                _fn_schema(
                    "read_notebook_note",
                    "Read numbered lines from a saved Notebook note by note_id.",
                    {
                        "note_id": {"type": "integer"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    ["note_id"],
                ),
                _fn_schema(
                    "patch_notebook_source",
                    "Patch a Notebook source atomically (requires user approval). Choose one mode: (1) full replacement: replace_all=true + new_text, (2) line-range: start_line + end_line + new_text, (3) text match: old_text + new_text, (4) batch: edits=[...], (5) rename only: new_title.",
                    {
                        "source_id": {
                            "type": "integer",
                            "description": "Database source_id (e.g., from (source_id=N) or list_notebook_sources).",
                        },
                        "replace_all": {
                            "type": "boolean",
                            "description": "Set true to replace the entire source content with new_text without old_text or line numbers.",
                        },
                        "start_line": {
                            "type": "integer",
                            "description": "1-based start line (required for line-range edits unless replace_all=true or old_text is set).",
                        },
                        "end_line": {
                            "type": "integer",
                            "description": "1-based inclusive end line (clamped to EOF; defaults to start_line).",
                        },
                        "old_text": {
                            "type": "string",
                            "description": "Existing text block to match uniquely when not using replace_all or pure line ranges.",
                        },
                        "new_text": {
                            "type": "string",
                            "description": "Replacement text for single-hunk or replace_all updates.",
                        },
                        "new_title": {
                            "type": "string",
                            "description": "Optional updated title (can be passed alone for a title-only rename).",
                        },
                        "edits": {
                            "type": "array",
                            "description": "Multiple non-overlapping edits applied atomically in one pass.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "start_line": {"type": "integer"},
                                    "end_line": {"type": "integer"},
                                    "old_text": {"type": "string"},
                                    "new_text": {"type": "string"},
                                },
                                "required": ["new_text"],
                            },
                        },
                    },
                    ["source_id"],
                ),
            ]
        )

        async def _search_nb(args: dict[str, Any]) -> str:
            return await search_notebook_tool(
                db,
                nb_id,
                str(args.get("query", "")),
                settings=settings,
                http_client=http_client,
            )

        async def _save_note(args: dict[str, Any]) -> str:
            content = await _resolve_notebook_save_content(
                args,
                db=db,
                conversation_id=conversation_id,
                exclude_message_id=exclude_message_id,
            )
            return await save_notebook_note_tool(
                db,
                nb_id,
                str(args.get("title", "")),
                content,
            )

        async def _save_source(args: dict[str, Any]) -> str:
            content = await _resolve_notebook_save_content(
                args,
                db=db,
                conversation_id=conversation_id,
                exclude_message_id=exclude_message_id,
            )
            raw_type = str(args.get("source_type", "markdown")).strip().lower()
            src_type: NotebookSourceType = "text" if raw_type == "text" else "markdown"
            out = await save_notebook_source_tool(
                db,
                nb_id,
                str(args.get("title", "")),
                content,
                source_type=src_type,
            )
            await db.record_audit_event(
                actor=actor,
                action="tool.save_notebook_source",
                target=f"{nb_id}:{str(args.get('title', ''))[:80]}",
            )
            return out

        async def _list_nb_sources(args: dict[str, Any]) -> str:
            del args
            return await list_notebook_sources_tool(db, nb_id)

        async def _read_nb_source(args: dict[str, Any]) -> str:
            return await read_notebook_source_tool(
                db,
                nb_id,
                int(args.get("source_id", 0)),
                start_line=int(args.get("start_line", 1)),
                end_line=int(args.get("end_line", 250)),
            )

        async def _list_nb_notes(args: dict[str, Any]) -> str:
            return await list_notebook_notes_tool(
                db,
                nb_id,
                query=str(args.get("query", "")),
            )

        async def _read_nb_note(args: dict[str, Any]) -> str:
            return await read_notebook_note_tool(
                db,
                nb_id,
                int(args.get("note_id", 0)),
                start_line=int(args.get("start_line", 1)),
                end_line=int(args.get("end_line", 250)),
            )

        async def _patch_nb_source(args: dict[str, Any]) -> str:
            sid = int(args.get("source_id", 0))
            raw_edits = (
                args.get("edits")
                if "edits" in args and args["edits"] is not None
                else None
            )
            out = await patch_notebook_source_tool(
                db,
                nb_id,
                sid,
                old_text=str(args.get("old_text", "") or ""),
                new_text=str(args.get("new_text", "") or ""),
                new_title=(
                    str(args["new_title"])
                    if args.get("new_title") is not None
                    else None
                ),
                start_line=parse_optional_int(args.get("start_line")),
                end_line=parse_optional_int(args.get("end_line")),
                edits=raw_edits,
                replace_all=parse_optional_bool(args.get("replace_all")),
            )
            await db.record_audit_event(
                actor=actor,
                action="tool.patch_notebook_source",
                target=f"{nb_id}:{sid}",
            )
            return out

        handlers["search_notebook"] = _search_nb
        handlers["save_notebook_note"] = _save_note
        handlers["save_notebook_source"] = _save_source
        handlers["list_notebook_sources"] = _list_nb_sources
        handlers["read_notebook_source"] = _read_nb_source
        handlers["list_notebook_notes"] = _list_nb_notes
        handlers["read_notebook_note"] = _read_nb_note
        handlers["patch_notebook_source"] = _patch_nb_source

    return schemas, handlers

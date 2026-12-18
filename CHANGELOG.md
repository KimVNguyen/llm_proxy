# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Processing Queues Dashboard & Live Sources Indexing Indicator (`db/requests.py`, `routes_logs.py`, `_queues_panel.html`, `_settings_panel.html`, `_sidebar_chats.html`, `_notebook_right_sidebar.html`):**
  - Added **Settings → Processing Queues** (`/?tab=settings&section=queues`, `GET /ui/partials/queues`, `POST /ui/partials/queues/{job_id}/cancel`, `POST /ui/partials/queues/{job_id}/retry`) to inspect Procrastinate queues (`llm_notebooks`, `llm_batch`), active workers, enriched Notebook/Source targets, status filters, 4s auto-refresh while jobs are active, and job cancel/abort/retry controls.
  - Fixed `_sidebar_chats.html` to recognize `indexing_status == "refining"` (alongside `pending`/`indexing`) so re-indexing sources display the pulsing `•` indicator, auto-poll every 4s, and show an `Indexing (N)` link to Processing Queues on both the Explorer and right-sidebar Sources screens.
- **Streamlined Workbench, Quick Open, Inline Creation & Auto-Retry (`worker.py`, `notebooks_rag.py`, `routes_notebooks_notes.py`, `ui.js`, `ui_monaco.js`, `ui_chat_cards.js`):**
  - Added Procrastinate periodic failed-source retry sweep (`llm_proxy.sweep_failed_notebook_sources` every 15m via `sweep_failed_notebook_sources`) and one-click **Retry failed sources** (`POST /ui/partials/notebooks/{notebook_id}/sources/reindex-failed`) in the Explorer Sources header.
  - Replaced `window.prompt()` source/note creation with VS Code-style inline tree inputs (`openInlineTreeInput`), added drag-and-drop file upload onto `#sidebar-notebook-sources-menu`, and made Explorer row actions hover/focus-only.
  - Added keyboard **Quick Open** palette (`Ctrl+K` / `Cmd+K`, `#vscode-quick-open`) to jump to any Notebook, Source, Note, Chat, or quick action.
  - Added an **Active-File Context Chip** (`#composer-active-file-chip`) above the Notebook chat composer and dynamic `Keep All` / `Undo All` batch labels in `#copilot-review-tray`.
  - Extracted Notebook Notes & Studio routes into `src/llm_proxy/ui/routes_notebooks_notes.py`.
- **Readiness Probe (`server.py`, `protocols.py`):**
  - Added `GET /readyz` verifying live PostgreSQL connectivity via `Database.check_health()` (returns `200 {"status": "ready", "database": "ok"}` or `503 {"status": "not_ready", "database": "unreachable"}`).

### Changed
- **VS Code Dark Modern Workbench UI (`base.html`, `ui.css`, `ui.js`, `_icons.html`):**
  - Redesigned the web UI shell with a VS Code Dark Modern palette (`#181818` chrome, `#1f1f1f` editor/canvas, `#2b2b2b` crisp borders), compact Top Title Bar with Primary/Chat sidebar toggle buttons, far-left `48px` Activity Bar (Explorer, Search, and bottom-pinned Settings gear), resizable Primary Left Sidebar splitter, and Bottom Status Bar (`#vscode-statusbar`).
  - Added dedicated **Notebooks** (`#activity-explorer-btn`) and **Chats** (`#activity-chats-btn`) icons to the far-left Activity Bar that switch the Primary Left Sidebar between a flat full-height Notebooks view and a flat full-height Chats view (no top-level collapsible split sections). Each Notebook renders as a full-height collapsible accordion (`.sidebar-notebook-accordion`) that fills the sidebar when opened and pins collapsed notebooks below it to the bottom without nested inner scrollbars; inside an active Notebook, **Chats**, **Sources**, and **Notes** remain collapsible tree sections, while standalone **Chats** are grouped by recency (**Today**, **This Week**, **Older** via `group_conversations_by_recency` in `sidebar.py`).
  - Expanded active chats (`_chat_panel.html` and Notebook chats with no editor tab open) to fill all remaining screen width to the right of the left sidebar, while docking Chat on the right when a Monaco editor tab is open.
- **Simplified Unified Monaco Editing (`_notebooks_panel.html`, `_notebook_right_sidebar.html`, `_notebook_source_viewer.html`, `ui_monaco.js`, `ui_panels.js`, `routes_notebooks.py`):**
  - Removed the redundant legacy inline `<textarea data-code-editor>` form in favor of unified Monaco editing.
  - Moved Inline Diff, Markdown Preview, Indexed Chunks, Save, and Close actions into compact VS Code-style icon buttons on the right of the tab bar, paired with a slim inline-editable breadcrumb bar (`#notebook-editor-breadcrumb`) and live cursor/save sync in the bottom Status Bar.
  - Made Notebook **Notes** directly editable and saveable in Monaco via `POST /ui/notebooks/{notebook_id}/notes/{note_id}/save`.
  - Added 1-click quick Markdown source creation (`POST /ui/notebooks/{notebook_id}/sources/quick` + `+` icon in Sources header), 1-click quick Note creation (`POST /ui/notebooks/{notebook_id}/notes/quick` + `+` icon and collapsible `+ New note` inline form in the Explorer Notes tree), and debounced 1.5s auto-save (paused during Inline Diff review and conflicts) with an **Auto-save editor changes** toggle in General Settings (`#setting-editor-autosave`).
  - Added an **Editor autocomplete** toggle in General Settings (`#setting-editor-autocomplete`, enabled by default) persisted in `localStorage` (`llm_proxy_editor_autocomplete`) and wired live to Monaco's suggestion options (`quickSuggestions`, `suggestOnTriggerCharacters`, `wordBasedSuggestions`, `acceptSuggestionOnEnter`, `tabCompletion`).
  - Added an **Index Status** card (`#notebook-source-index-card`) to the Notebook Source Inspector (`_notebook_source_viewer.html`) showing indexing status (`Smart`, `Fast`, `Refining…`, `Fallback`), chunking mode, `embedded_count / total_chunks` vector progress, one-click `Re-index`, and 3s auto-refresh while refining.
  - Added local `llama.cpp` services (`llama-embed` serving `embeddinggemma-2` and `llama-chunker` serving `gemma-4-e2b-it`) to `docker-compose.yml` so Notebook RAG chunking and embeddings run locally on `bosgame` without waking the remote GPU node.
- **Copilot-Style Inline Source Diff & Keep/Undo Review (`notebook_tools.py`, `chat_runner.py`, `_notebooks_panel.html`, `ui_monaco.js`, `ui_chat_cards.js`, `ui.css`):**
  - Enriched `patch_notebook_source` `tool_approval` SSE events with structured diff metadata (`source_id`, `source_title`, `original_content`, `proposed_content`, `additions`, `deletions`) in a single DB read via `prepare_notebook_source_patch_with_meta`.
  - Added a compact **Changed Files** review tray above the Chat composer (`#copilot-review-tray`) showing changed files with `+X -Y` line stats, clickable file focus, and `Keep` / `Undo` actions, plus compact `Edited <source> +X -Y` stream cards.
  - Added automatic inline Monaco diff preview scrolled to the first changed hunk with a floating bottom-center **`Keep` | `Undo` | `1 of N ↑ ↓`** review bar (`#copilot-editor-review-bar`) synced across editor, tray, and chat card decisions.

### Fixed
- **Settings & Processing Queues Scroll (`ui.css`):**
  - Added `flex: 1 1 auto; min-height: 0; overflow-y: auto` on `body.vscode-workbench .main-content > .page-panel` so **Processing Queues** and all Settings sections scroll cleanly inside the workbench shell.
- **Open Source/Note from Settings or Chat (`ui_monaco.js`):**
  - Clicking a Source or Note in the left Explorer sidebar while viewing Settings or standalone Chat now automatically loads the Notebook workspace into `#tab-content` via `ensureNotebookWorkspace()` before opening the Monaco editor tab.
- **Notebook Smart Indexing Fallback on Multi-Model Instances & Thinking Models (`notebooks_rag.py`):**
  - Fixed `index_notebook_source_job` to fall back to `instance.model_name` or `instance.models[0]` when `NOTEBOOK_CHUNKING_MODEL` is unset, preventing empty `"model"` requests that caused sources to land in `Fallback` (`failed`) status.
  - Updated `_extract_json_array` to strip `<think>...</think>` blocks before extracting JSON chunk spans and added structured warning logs for upstream HTTP/parse failures.

## [0.4.1] - 2026-12-14

### Added
- **Built-in Chat Harness Tools (Files & Patch, Terminal, Web Search & Fetch, Active Notebook):**
  - Added workspace-jailed file and patch tools (`list_files`, `grep_search`, `read_file`, `patch_file`, `write_file`) and env-scrubbed terminal execution (`run_command`) in `src/llm_proxy/ui/builtin_tools.py`, mounted via `AGENT_WORKSPACE_HOST_PATH:/workspace` in `docker-compose.yml`, gated by `AGENT_WORKSPACE_ROOT` / `AGENT_ALLOW_TERMINAL` and interactive **Approve / Deny** SSE cards (`AGENT_REQUIRE_TOOL_APPROVAL=true` default, `/ui/chat/tool-approval/{approval_id}`), with traversal, symlink, `.env`/key blocking, and audit logging (`tool.patch_file`, `tool.write_file`, `tool.run_command`).
  - Added `web_search` (`brave` default with bounded in-memory TTL result caching, `duckduckgo`, `searxng`, `tavily`, or `none`) and SSRF-safe `fetch_url` (public-IP validation, redirect refusal, HTML text extraction), plus active Notebook tools (`search_notebook`, `save_notebook_note`) automatically available in Notebook-scoped chats.
  - Integrated built-in tool toggles (`Built-in Tools`) into the Chat Harness drawer (`_chat_panel.html`, `ui.js`, `routes_chat.py`, `ChatTurnRunner`, `execute_tool_calls`).
- **Two-Stage Logical Notebook Chunking & Adaptive Retrieval:**
  - Stage 1 structure-aware chunker (`parse_atomic_blocks`, `build_structural_chunks` in `src/llm_proxy/notebooks_rag.py`) keeps fenced code blocks, Markdown tables, User+Assistant chat turns, and `[Page N]` PDF markers intact with character offsets and `heading_path` metadata.
  - Stage 2 async Procrastinate indexer (`llm_proxy.index_notebook_source` on queue `llm_notebooks`, `NOTEBOOK_SMART_CHUNKING_MODE=auto` default) wakes sleeping GPU nodes via `acquire_and_prepare_upstream`, performs index-only LLM span selection (`llm_logical_chunk_blocks`) with gap repair, optionally batch-embeds chunks, and atomically swaps chunks via `replace_notebook_chunks`.
  - Added SHA-256 source deduplication, in-place updates for re-saved chats (`origin_conversation_id`), SQL-native `pgvector` cosine similarity search (`search_notebook_chunks_vector`), `context_summary` GIN indexing, adaptive full-context stuffing vs. Hybrid RRF (`select_notebook_prompt_context`), balanced Studio sampling (`select_notebook_studio_context`), and `POST /api/notebooks/{id}/sources/{source_id}/reindex` + UI `Smart Index` controls.
- **Chat-to-Notebook Workflows & Multi-Chat Notebooks:**
  - Added a `Notebook ▾` menu in `_chat_panel.html` and `+ Add Chat ▾` menu in `_notebooks_panel.html` to move standalone chats into a Notebook or snapshot chat transcripts as searchable Markdown RAG sources.
  - Added Notebook conversation management (`+ New Chat`, `#notebook-chat-select` thread switcher, `Move to Chats` detach action, and `Delete Chat` permanent deletion via `POST /ui/partials/notebooks/{id}/chats/{conversation_id}/delete` with audit event `notebook.chat.delete`) with live OOB `#sidebar-chats` updates and `HX-Push-Url` state synchronization.
  - Added Bearer-authenticated `/api/notebooks/{id}/chats/{conversation_id}` (`POST`/`DELETE`) and `/api/notebooks/{id}/sources/from-chat/{conversation_id}` (`POST`) endpoints with audit events (`notebook.chat.assign`, `notebook.chat.detach`, `notebook.source.from_chat`).
- **Notebook Note Recall & Live Tool Status Indicators:**
  - Added built-in Notebook note recall tools (`list_notebook_notes` with optional `query` filter and `read_notebook_note`) in `src/llm_proxy/ui/builtin_tools.py` so Notebook-scoped chats can inspect saved notes alongside sources.
  - Added live tool-execution status SSE events (`state: "tool"`) via `on_tool_start` in `execute_tool_calls` (`src/llm_proxy/ui/mcp_tools.py`, `src/llm_proxy/ui/chat_runner.py`) and inline `.chat-tool-badge` / `.chat-tool-pill` indicators in `src/llm_proxy/static/ui.js` and `src/llm_proxy/static/ui.css`.
- **Chronological Broken-Out Thinking Blocks:**
  - Added additive `segments JSONB` persistence on `llm_chat_messages` (`src/llm_proxy/db/schema.py`, `src/llm_proxy/db/chat.py`, `ChatMessage.segments`), segment tracking across reasoning/output transitions and tool rounds in `ChatStreamManager` (`src/llm_proxy/ui/chat_service.py`), `sync` replay in `/ui/chat/stream/{message_id}`, shared Jinja macro `render_assistant_body` (`src/llm_proxy/templates/_chat_turn_body.html` used by `_chat_panel.html` and `_notebooks_panel.html`), and live DOM segment rendering in `src/llm_proxy/static/ui.js` (`ui.js?v=5`).

### Fixed
- **Notebook `save_notebook_source` Built-in Tool:**
  - Added `save_notebook_source` (`save_notebook_source_tool` in `src/llm_proxy/ui/builtin_tools.py`) to Notebook-scoped chats so asking the LLM to save content to Sources persists a searchable document in the Sources pane (with `tool.save_notebook_source` audit logging) instead of falling back to `save_notebook_note`.
- **Chat & Notebook Streaming Resume on Page Refresh:**
  - Added `data-streaming-message-id`, `.chat-turn-header` status badges, and `.chat-thinking` panels to `_notebooks_panel.html` so refreshing a streaming Notebook chat resumes the live SSE stream, and added null guards for `thinkingDetails`/`thinkingPre` in `src/llm_proxy/static/ui.js`.
  - Updated `src/llm_proxy/static/ui.js` to synchronize the browser URL via `history.replaceState` on `event: conversation` and `#notebook-chat-select` changes, and bumped `ui.js?v=2` in `src/llm_proxy/templates/base.html`.
  - Updated `ChatStreamManager` and `/ui/chat/stream/{message_id}` to replay `sources` and active `tool_approval` events on resume, report `stopped`/`failed` terminal states accurately, and emit `Cache-Control: no-cache` / `X-Accel-Buffering: no` headers on chat SSE streams.
- **Destructive Action Confirmation Gates & Approval Preview:**
  - Enforced non-empty `hx-confirm` confirmation prompts across all destructive HTMX actions (notebooks in both header and sidebar, sources, notes, chats, messages, MCP servers, nodes, instances, power leases, and batch job cancellation) with a template-wide invariant test (`tests/test_ui.py`) and Chromium Playwright dialog tests (`tests/test_browser_e2e.py`), and bumped `ui.css?v=3` / `ui.js?v=3` in `src/llm_proxy/templates/base.html`.
  - Updated `preview_notebook_source_patch` (`src/llm_proxy/ui/builtin_tools.py`) and `ChatTurnRunner` (`src/llm_proxy/ui/chat_runner.py`) to render a bounded line-by-line fallback diff preview when a target Notebook source is missing or `old_text` is non-unique.
  - Included `(source_id=N)` database IDs alongside `[idx]` citation markers in Notebook prompt/search blocks (`src/llm_proxy/notebooks_rag.py`), added available-source ID hints to `read_notebook_source`/`patch_notebook_source`/approval preview errors (`src/llm_proxy/ui/builtin_tools.py`), and surfaced inline error/denied output snippets in the `Tools used (N)` UI trace list (`src/llm_proxy/static/ui.js`, `ui.js?v=4`).
  - Added `use_last_assistant_message` support to `save_notebook_note` and `save_notebook_source` (`src/llm_proxy/ui/builtin_tools.py`), bounded 1-retry recovery on upstream HTTP 500 malformed tool-call JSON errors (`src/llm_proxy/ui/chat_runner.py`), and 1-click **Copy** / **Save Note** buttons (`POST /ui/partials/notebooks/{id}/notes/from-message/{message_id}`) on Notebook assistant turns (`src/llm_proxy/templates/_notebooks_panel.html`, `src/llm_proxy/ui/routes_notebooks.py`).
- **Mobile Composer Width Containment:** Switched `.chat-composer-wrap` from CSS Grid to a column flex container (`min-width: 0`, `max-width: min(820px, 100%)` on `.chat-composer-pill`) and set `width: 0; min-width: 0` on `.composer-model-select` (`src/llm_proxy/static/ui.css`, `ui.css?v=8`) so long GGUF model names no longer stretch the bottom composer bar past narrow mobile screens.
- **Unified Context Budgeting & Overflow Compaction Recovery:** Updated `select_context_window` (`src/llm_proxy/ui/chat_service.py`) and `ChatTurnRunner` (`src/llm_proxy/ui/chat_runner.py`) to reserve Notebook source and tool-schema token budgets before slicing history, and added automatic 1-retry compaction when an upstream `llama-server` returns HTTP 400 `exceed_context_size_error` with its runtime `n_ctx`.
- **RAG-First Notebook Context Cap:** Added `notebook_full_context_max_tokens` (`NOTEBOOK_FULL_CONTEXT_MAX_TOKENS=2000` default in `src/llm_proxy/config.py`, `src/llm_proxy/notebooks_rag.py`, `.env.example`) so Notebook chats only inject all full sources when the total fits within 2,000 tokens, otherwise using Hybrid RRF RAG chunks and on-demand `read_notebook_source`.
- **KV-Cache-Stable Notebook Message Ordering:** Updated `ChatTurnRunner._build_api_messages` (`src/llm_proxy/ui/chat_runner.py`) to attach dynamic Notebook RAG/source blocks to the latest `user` turn instead of before prior conversation history, preserving upstream `llama-server` KV prefix cache hits across follow-up turns.
- **Per-Turn Prefill & Decode Performance Metrics:** Captured `llama.cpp` `timings` (plus wall-clock TTFT/decode and `usage` fallback) in `SSEStreamAccumulator` (`src/llm_proxy/routes/openai_proxy.py`) and `ChatTurnRunner` (`src/llm_proxy/ui/chat_runner.py`), emitting and persisting a `.chat-turn-metrics` summary line after each completed turn (`_chat_turn_body.html`, `ui.js?v=14`, `ui.css?v=16`).
- **Chat Scroll-Lock During Streaming:** Updated `#chat-messages` scroll tracking in `src/llm_proxy/static/ui.js` (`ui.js?v=15`) and `src/llm_proxy/static/ui.css` (`ui.css?v=17`) so scrolling up locks `scrollTop` in place while new tokens continue rendering, and auto-scroll only resumes when the user scrolls back to the bottom or sends a new message.
- **Runaway Chat Kill & Reload Stop Recovery:** Added `ChatStreamManager.stop_conversation` (`src/llm_proxy/ui/chat_service.py`), `POST /ui/chat/conversations/{conversation_id}/stop` (`src/llm_proxy/ui/routes_chat.py`), orphaned-stream cleanup on `/ui/chat/stream/{message_id}` when no live job exists, per-turn `Stop` buttons (`data-stop-message`) on streaming assistant turns in `_chat_panel.html` and `_notebooks_panel.html`, and resilient resume in `src/llm_proxy/static/ui.js` (`ui.js?v=16`).
- **Persistent Tool Approval Cards & Interactive Feedback Loop:** Persisted `approval` segments (tool name, diff preview, decision, and feedback) in `ChatTurnRunner._request_tool_approval` (`src/llm_proxy/ui/chat_runner.py`, `_chat_turn_body.html`, `ui.js?v=18`, `ui.css?v=18`) so diff cards remain visible across turns and page reloads, and added a **Send Feedback** input on approval cards plus automatic main-composer routing (`activePendingApprovalHandler` in `ui.js`) so typing in the main chat box while an approval is pending sends feedback directly to the LLM instead of queuing.
- **Ctrl+Enter Send Toggle:** Added **Ctrl+Enter sends message** (`#setting-ctrl-enter-to-send` in `src/llm_proxy/templates/_settings_panel.html`, `llm_proxy_ctrl_enter_to_send` in `src/llm_proxy/static/ui.js`, `ui.js?v=19`) supporting Ctrl+Enter / Cmd+Enter send in Chat and Notebooks independently of the `Enter sends message` toggle.
- **Config Test Isolation & Worker Readiness:** Isolated `tests/test_config.py` from host `.env` files via `monkeypatch.chdir(tmp_path)`, added a heartbeat liveness probe and Docker Compose healthcheck for `llm_proxy.worker` (`src/llm_proxy/worker.py`, `docker-compose.yml`), wired `NOTEBOOK_FULL_CONTEXT_MAX_TOKENS` in `docker-compose.yml`, and documented the explicit `secret_box` persistence contract on `Database.__init__` (`src/llm_proxy/db/__init__.py`).
- **Streamlining & Concurrency Bugfixes:**
  - Fixed cancelled batch worker wake race by introducing `Database.claim_queued_request` (`WHERE id = %s AND status IN ('queued', 'waking') RETURNING id` in `src/llm_proxy/db/requests.py`) and verifying/claiming queued jobs before waking GPU nodes in `execute_batch_request` (`src/llm_proxy/worker.py`).
  - Fixed `chat_regenerate` and `chat_edit_message` (`src/llm_proxy/ui/routes_chat.py`) to preserve active `mcp_servers` and `builtin_tools`, and fixed `delete_chat_partial` (`routes_chat.py`) and `detach_chat_from_notebook_partial` (`routes_notebooks.py`) to pass `settings` cleanly to sidebar rendering.
  - Wired Studio generate/refresh forms in `src/llm_proxy/templates/_notebook_right_sidebar.html` to include `#chat_model` (`hx-include="#chat_model"`, `hx-disabled-elt="find button"`).

### Changed
- Extracted shared `format_conversation_markdown` domain helper (`src/llm_proxy/models.py`, re-exported via `src/llm_proxy/ui/chat_service.py`) used by both Markdown export and chat-to-source ingestion.
- Updated `delete_notebook` (`src/llm_proxy/db/notebooks.py` and `FakeDatabase`) to detach linked conversations (`notebook_id = NULL`) back to standalone chats instead of leaving orphaned references.
- Consolidated `details.chat-export-menu` outside-click, `Escape` focus restoration, and `#notebook-chat-select` `change` listeners into top-level delegated handlers in `src/llm_proxy/static/ui.js`, alongside closed-dropdown A11Y hiding and 44px touch targets in `src/llm_proxy/static/ui.css`.
- Anchored Notebook Chat top bar, model selector, and message composer inside `.notebooks-chat-viewport` (`src/llm_proxy/templates/_notebooks_panel.html`, `src/llm_proxy/static/ui.css`, `src/llm_proxy/templates/base.html`) so `#chat-messages` scrolls independently across desktop and mobile viewports without moving header or composer controls off-screen.
- Unified Standalone Chat and Notebook Chat around an obsidian-graphite Antigravity/Gemini dark workspace (`src/llm_proxy/static/ui.css`, `src/llm_proxy/templates/_chat_panel.html`, `src/llm_proxy/templates/_notebooks_panel.html`, `src/llm_proxy/templates/base.html`) with a full-bleed viewport, two-row floating composer card, inline SVG sidebar pencil/trash icons (`src/llm_proxy/templates/_sidebar_chats.html`), live active-notebook title sync on rename (`src/llm_proxy/static/ui.js`), and removal of top notebook administration controls once a notebook is selected.
- Moved `#chat_model` into the bottom floating composer card toolbar (`.chat-composer-toolbar` via `.composer-model-select`) across Standalone Chat and Notebook Chat (`src/llm_proxy/templates/_chat_panel.html`, `src/llm_proxy/templates/_notebooks_panel.html`, `src/llm_proxy/static/ui.css`, `src/llm_proxy/templates/base.html`) so model selection sits inside the chat input card like Antigravity, and removed the redundant `Sources` chip from the Notebook Chat composer toolbar.
- Removed the mobile `"LLM Proxy"` top header bar (`<header class="topbar">`) in favor of a floating `#sidebar-toggle` menu button and inline Standalone Chat `#mobile-new-chat-btn` (`src/llm_proxy/templates/base.html`, `src/llm_proxy/templates/_chat_panel.html`, `src/llm_proxy/static/ui.css`, `src/llm_proxy/static/ui.js`) so mobile chat and notebooks use the full `100dvh` viewport.
- Compacted `.composer-model-select` (`max-width: 170px` mobile / `200px` desktop, `min-height: 28px`) and `.composer-chip-btn` into subtle Antigravity-style ghost chips (`src/llm_proxy/static/ui.css`, `ui.css?v=9`).
- Moved Notebook Chat conversation switching out of the topbar dropdown (`#notebook-chat-select`) into a collapsible sidebar `Chats` submenu (`#sidebar-notebook-chats-menu` with inline rename and delete actions in `src/llm_proxy/templates/_sidebar_chats.html`, `src/llm_proxy/ui/sidebar.py`, `src/llm_proxy/ui/routes_chat.py`, `src/llm_proxy/static/ui.css`, `src/llm_proxy/static/ui.js`) and bumped assets to `ui.css?v=10` and `ui.js?v=8`.
- Moved Notebook **Sources** and **Notes & Studio** out of the bottom chat composer (`Notes (N)` chip removed) and full-page split views into a unified collapsible right sidebar (`#notebook-right-sidebar` in `src/llm_proxy/templates/_notebooks_panel.html`, `src/llm_proxy/static/ui.css`, `src/llm_proxy/static/ui.js`, `src/llm_proxy/ui/routes_notebooks.py`) toggled by a header reveal button (`#notebook-right-toggle`), and bumped assets to `ui.css?v=11` and `ui.js?v=9`.
- Added an **Enter sends message** toggle (`#setting-enter-to-send`, defaulting to enabled/`Yes` and persisted in `localStorage`) under Sidebar Settings (`src/llm_proxy/templates/base.html`, `src/llm_proxy/static/ui.css`, `src/llm_proxy/static/ui.js`) for both Standalone Chat and Notebook Chat, and bumped assets to `ui.css?v=12` and `ui.js?v=10`.
- Consolidated all settings (`General` with `#setting-enter-to-send`, `Nodes & Power`, `Request Log`, `Batch Queue`, and `MCP Tools`) into a unified Settings screen (`#settings-panel` in `src/llm_proxy/templates/_settings_panel.html`, `/ui/partials/settings` in `src/llm_proxy/ui/__init__.py`) with a dedicated `.settings-sidebar` tab list, single `#sidebar-settings-link` footer entry in `src/llm_proxy/templates/base.html`, and bumped assets to `ui.css?v=13` and `ui.js?v=11`.
- Removed character truncation and the `260px` container height cap on tool-approval diff previews across `patch_notebook_source`, `patch_file`, `write_file`, and `run_command` (`preview_file_patch`, `preview_file_write`, `_build_unified_diff`, and `_format_fallback_diff` in `src/llm_proxy/ui/builtin_tools.py`; `src/llm_proxy/ui/chat_runner.py`), removed duplicate desktop `.chat-approval-preview` CSS rules in `src/llm_proxy/static/ui.css`, and bumped assets to `ui.css?v=14`.
- Added an in-flight **Chat Message Queue** tray (`#chat-queue-tray` in `src/llm_proxy/templates/_chat_queue_tray.html`, included in `_chat_panel.html` and `_notebooks_panel.html`) right above the bottom composer so messages sent during streaming queue cleanly with per-item Edit, Remove, Clear all, and paused-turn Send next controls (`src/llm_proxy/static/ui.js`, `src/llm_proxy/static/ui.css`), bumping assets to `ui.css?v=15` and `ui.js?v=12`.
- Upgraded the Chat Harness patch & Notebook context pipeline (`src/llm_proxy/ui/builtin_tools.py`, `src/llm_proxy/ui/mcp_tools.py`, `src/llm_proxy/ui/chat_runner.py`, `src/llm_proxy/notebooks_rag.py`) with line-range (`start_line`/`end_line`) patching, cascading tolerant substring/fuzzy block matching (`_resolve_text_patch`), pre-approval validation with closest-line recovery hints, numbered full-context source injection, and suppression of redundant `read_notebook_source`/`search_notebook` tool schemas when full sources are already in context.
- Added four tool-calling latency speedups across the harness and UI: atomic multi-edit batching (`edits: [...]` via `_resolve_multi_text_patch` in `src/llm_proxy/ui/builtin_tools.py`), concurrent execution of contiguous read-only built-in tool calls (`execute_tool_calls` in `src/llm_proxy/ui/mcp_tools.py`), optional **Fast finish after saves & patches** short-circuiting (`#setting-fast-write-finish` in `src/llm_proxy/templates/_settings_panel.html`, `src/llm_proxy/static/ui.js`, `src/llm_proxy/ui/routes_chat.py`, `src/llm_proxy/ui/chat_runner.py`, default enabled), and history argument compaction for completed write calls (`_compact_completed_tool_calls`), bumping UI script asset to `ui.js?v=13`.
- Improved `patch_notebook_source` and `patch_file` full-replacement and rename ergonomics (`src/llm_proxy/ui/builtin_tools.py`, `src/llm_proxy/ui/chat_runner.py`, `src/llm_proxy/notebooks_rag.py`): added `replace_all: bool` full-content replacement with non-empty source prevalidation, EOF `end_line` clamping for `1 <= start_line <= total_lines`, standalone `new_title` renames without dummy text patches, explicit parameter descriptions in tool schemas, and actionable line-count + `replace_all=true` recovery errors when no target is specified.
- **Modular Backend & UI Decomposition:** Split monolithic modules into focused submodules—`src/llm_proxy/ui/patch_engine.py`, `workspace_tools.py`, `web_tools.py`, and `notebook_tools.py` behind `builtin_tools.py`; `src/llm_proxy/notebooks_chunking.py` behind `notebooks_rag.py`; `src/llm_proxy/ui/chat_runner_helpers.py` and extracted runner helpers behind `chat_runner.py`; and `src/llm_proxy/static/ui_markdown.js`, `ui_panels.js`, and `ui_chat_cards.js` behind `ui.js` (deduplicating `escapeHtml` and bumping asset cache-bust query tags to `?v=20` in `base.html`).
- **Process Flow & Concurrency Streamlining:**
  - **Per-Round GPU Slot Acquisition & Pool Sizing:** Added `acquire_execution_slot` and `acquire_slot` control (`src/llm_proxy/dispatch.py`), configured explicit `AsyncConnectionPool(min_size=2, max_size=20)` (`src/llm_proxy/db/__init__.py`), and scoped advisory locks strictly around each inference/compaction round in `ChatTurnRunner` (`src/llm_proxy/ui/chat_runner.py`) so GPU slots release during tool execution and human approval waits.
  - **Warm-Path Dispatch & Parallel Probing:** Added single-query `get_instance_dispatch_meta` and combined `acquire_lease` CTE node activity update (`src/llm_proxy/db/nodes.py`, `src/llm_proxy/upstream.py`), freshness tracking + cache invalidation in `StatusSnapshotCache` (`src/llm_proxy/ui/status_cache.py`) with `ping_only_if_ssh_closed=True` (`src/llm_proxy/server.py`) and warm-target wake skip (`dispatch.py`), parallelized `check_node_or_instances_health` (`src/llm_proxy/health.py`), aborted `/api/show` sweeps early on 404 while parallelizing remaining 200 checks (`src/llm_proxy/model_sync.py`), and skipped unused catalog queries in `build_batch_context(..., list_only=True)` (`src/llm_proxy/ui/routes_logs.py`).
  - **Single-Pass Patching, SSE Parsing & Parallel MCP Discovery:** Unified `prepare_notebook_source_patch` / `prepare_file_patch` (`src/llm_proxy/ui/notebook_tools.py`, `workspace_tools.py`, `builtin_tools.py`, `chat_runner.py`) to share prevalidation and approval diff previews, added single-parse `SSEStreamAccumulator.feed_event` and `_process_and_sanitize_sse_line` (`src/llm_proxy/routes/openai_proxy.py`, `chat_runner.py`), and parallelized MCP server/secret lookups (`src/llm_proxy/ui/mcp_tools.py`).
  - **Notebook RAG, Bulk Persistence & Smart Indexing:** Replaced `list_notebooks` correlated subqueries with `LEFT JOIN` counts, extracted `_insert_notebook_chunks_bulk`, and added `set_notebook_chunk_embeddings_batch` (`src/llm_proxy/db/notebooks.py`); unified `_fetch_embeddings_from_instance`, passed `enabled_sources` into context builders, parallelized lexical search + query embedding via `asyncio.gather`, and released LLM leases before DB chunk/embedding batch persistence in `index_notebook_source_job` (`src/llm_proxy/notebooks_rag.py`).
  - **Targeted Notebook Right-Sidebar Swaps, Unified Chat Streams & Background MCP Sync:** Extracted `src/llm_proxy/templates/_notebook_right_sidebar.html` (`_render_right_sidebar` in `routes_notebooks.py`, `_notebooks_panel.html`, `_notebook_source_viewer.html`, `ui_panels.js`) so Studio/Notes/Sources mutations swap `#notebook-right-sidebar` without wiping `#chat-messages`, parallelized context builders (`ui/sidebar.py`, `ui/__init__.py`, `routes_chat.py`, `routes_notebooks.py`), unified chat streaming via `_iterate_turn_stream` with a single `conversation` event (`routes_chat.py`), scheduled non-blocking MCP auto-sync with lifespan cleanup (`routes_mcp.py`, `server.py`), avoided redundant sidebar refreshes in `ui.js`, and bumped static asset cache-bust tags to `?v=21` (`base.html`).
- **System-Prompt Placement for Notebook RAG Context:** Updated `ChatTurnRunner._build_api_messages` (`src/llm_proxy/ui/chat_runner.py`, `tests/test_builtin_tools.py`) to inject retrieved Notebook RAG/source context back into the `system` prompt ahead of conversation history instead of wrapping it inside the latest `user` message, preventing instruction drift.
- **Self-Hosted Monaco Editor Vendoring (Phase 1):** Vendored `monaco-editor@0.58.0` (`src/llm_proxy/static/vendor/monaco/0.58.0/vs/`, MIT) with lazy-loaded AMD/worker wrapper `src/llm_proxy/static/ui_monaco.js` (`base.html`, `worker-src 'self' blob:` CSP in `src/llm_proxy/middleware.py`).
- **Notebook Editor JSON API & Chat Sync (Phase 2):** Added `GET /ui/notebooks/{id}/sources/{source_id}/json` and conflict-safe `POST /ui/notebooks/{id}/sources/{source_id}/save` (`409 Conflict` with `current_source` on stale `expected_sha256` in `src/llm_proxy/ui/routes_notebooks.py`), `active_source_id` focused-tab system context forwarding (`src/llm_proxy/ui/routes_chat.py`, `src/llm_proxy/ui/chat_runner.py`), and `notebook_source_updated` SSE events when `patch_notebook_source`/`save_notebook_source` modifies a source.
- **VS Code / `code-server` 3-Pane Monaco Workbench (Phases 3–4):** Added reusable `_notebook_source_row.html` Explorer rows, auto-collapsed `#app-sidebar` in Notebooks, built a 3-pane resizable workbench (`#notebook-right-sidebar` Explorer | `#notebook-editor-pane` Monaco | `#notebook-chat-pane` Chat) with pointer + Arrow-key splitters (`_notebooks_panel.html`, `_notebook_right_sidebar.html`, `ui_panels.js`, `ui.css?v=19`), and implemented multi-tab Monaco state, `localStorage` tab/width persistence, `Ctrl+S` conflict-safe saving, Diff View, sanitized Markdown Preview, Chunks drawer, external tool-patch sync, and `htmx:beforeSwap` disposal (`ui_monaco.js?v=2`, `ui.js?v=22`, `ui_panels.js?v=22`).
- **Persisted Chat Turn Performance Metrics:** Appended `{"type": "metrics", "text": metrics_text}` to `job.segments` before `db.update_chat_message(...)` in `ChatTurnRunner.run` (`src/llm_proxy/ui/chat_runner.py`) so prefill/decode metrics persist across page reloads and tab switches.
- **Collapsible Explorer Tree, Inline Diff & Piecemeal Hunk Commits:** Grouped `Sources (N)` and `Notes (N)` into collapsible `<details class="notebook-tree-group">` sections in `_notebook_right_sidebar.html` (with note click-to-open in the middle Monaco pane), switched Monaco Diff View to editable inline diffs (`renderSideBySide: false`), and added `#notebook-editor-hunks-bar` with per-hunk **Commit** / **Revert** controls (`ui_monaco.js?v=3`, `ui.css?v=20`, `_notebooks_panel.html`).
- **Removed `Enter sends message` Setting:** Removed `#setting-enter-to-send` from `src/llm_proxy/templates/_settings_panel.html` and `src/llm_proxy/static/ui_panels.js` (`ui_panels.js?v=23`, `ui.js?v=23`), keeping Enter-to-send (with Shift+Enter for newline) and the `Ctrl+Enter sends message` toggle (`#setting-ctrl-enter-to-send`).

## [0.4.0] - 2026-12-12

### Added
- **Gemini / NotebookLM-Style Notebooks Workspace (Unified Sidebar):**
  - Unified **Chats** and **Notebooks** inside the main navigation sidebar (consolidated `+ New ▾` dropdown for `New Chat` and `New Notebook`, live search filtering, inline notebook/chat rename, delete, and isolated standalone vs. notebook conversation histories).
  - Dedicated 3-pane workspace (`/ui/?tab=notebooks&notebook_id=...`): **Sources** (upload `.md`/`.txt`/`.pdf` or paste text with per-source enable/disable checkboxes), **Notebook Chat** (scoped conversations with `[1]`, `[2]` grounded citations and collapsible `Sources used (N)` pills), and **Notes & Studio** (one-click **Summarize**, **FAQ**, **Briefing** generation + pinned notes).
  - Multi-layer upload security gauntlet in `src/llm_proxy/notebooks_rag.py` (filename traversal/null-byte checks, 5 MiB limit, executable/archive magic-byte rejection, PDF active-content blocking for `/JavaScript`/`/JS`/`/Launch`/`/EmbeddedFile`/`/OpenAction`/`/AA`/`/RichMedia`, page cap, and decompression-bomb char cap).
  - PostgreSQL schema (`llm_notebooks`, `llm_notebook_sources`, `llm_notebook_chunks` with `tsvector` GIN + `pgvector`, `llm_notebook_notes`, and `llm_chat_conversations.notebook_id`) and Bearer-authenticated `/api/notebooks` CRUD + upload API.

### Removed
- Replaced the earlier `llm_memory_collections` / `llm_memory_entries` prototype with the Notebooks workspace.

## [0.3.1] - 2026-12-12

### Added
- Staged GitHub Actions CI/CD pipeline (`.github/workflows/ci.yml`): `fast-gate` (`ruff` + unit/BDD/smoke), `integration-postgres` (`pgvector/pgvector:pg16`), `browser-e2e` (Playwright Chromium), `security-scan` (`gitleaks` + `pip-audit`), `container-smoke` (`runtime` Docker build + `trivy` + live `/healthz` & `/ui/` check), and `release-ready` gate.
- Real PostgreSQL + `pgvector` integration test suite (`tests/test_pg_integration.py`, `@pytest.mark.integration`).
- Playwright UI/CSP/layout/A11Y validation test (`test_playwright_ui_validation_tabs_alerts_layout_and_a11y` in `tests/test_browser_e2e.py`) and regression assertions for alerts and embeddings.

### Fixed
- Ambiguous `collection_name` column reference in `MemoryRepositoryMixin.search_memory_entries_lexical` (`src/llm_proxy/db/memory.py`) caught by the new `pgvector` integration test.
- `alert_box(message, kind)` argument order and empty-message guards in `_mcp_panel.html` and `_memory_panel.html`.
- CSP `EvalError` (`htmx:evalDisallowedError`) on `hx-trigger` auto-refresh filters in `_batch_jobs_list.html` / `_nodes_cards.html` (moved to `htmx:beforeRequest` in `ui.js` with `allowEval: false` in `base.html`) and Chromium `v`-flag regex escaping in slug `pattern` attributes.
- Blocked reserved `LLM_PROXY_*`, `DATABASE_URL`, `POSTGRES_*`, `SSH_*`, `AWS_*`, and `LD_*` env keys from `stdio` MCP subprocesses (`models.py`, `mcp_client.py`), bounded MCP HTTP JSON-RPC responses, and scrubbed `ValidationError` UI alerts (`routes_memory.py`).

## [0.3.0] - 2026-12-12

### Added
- Phase 6 Persistent Memory & Hybrid RAG: `llm_memory_collections` and `llm_memory_entries` tables on `pgvector/pgvector:pg16` (`tsvector` GIN index + `vector` column + trigger keywords).
- Bearer-authenticated `/api/memory/collections` and `/api/memory/collections/{name}/entries` CRUD API with audit logging.
- Hybrid Reciprocal Rank Fusion (RRF) retriever (`src/llm_proxy/memory_rag.py`) combining `always_include` rules, keyword triggers, PostgreSQL lexical `tsvector` ranking, and optional `/v1/embeddings` cosine similarity with graceful fallback.
- Dashboard **Memory** tab (`/ui/?tab=memory`, `/ui/partials/memory/*`) and per-chat **Memory Collections** toggles in the chat Harness drawer.

## [0.2.0] - 2026-12-12

### Added
- Phase 5 MCP server registry (`llm_mcp_servers` table, Fernet-encrypted API keys, SSRF/URL and gated `stdio` validation, `/api/mcp-servers` Bearer-authenticated CRUD API, and `mcp.upsert`/`mcp.delete` audit events).
- JSON-RPC 2.0 MCP client (`src/llm_proxy/mcp_client.py`) supporting `streamable_http`, `sse`, and setting-gated `stdio` transports with per-tool timeouts and scrubbed error reporting.
- Dashboard **MCP Tools** tab (`/ui/?tab=mcp`, `/ui/partials/mcp`) for registering servers, syncing `tools/list`, and deleting servers.
- Per-chat MCP server toggle in the chat Harness drawer and a bounded multi-round OpenAI `tool_calls` execution loop (`src/llm_proxy/ui/mcp_tools.py`, `ChatTurnRunner`) with strict `allowed_tools` enforcement and SSE `tool_call`/`tool_result` trace streaming.

## [0.1.3] - 2026-12-12

### Added
- Headless Chromium Playwright E2E browser test suite (`tests/test_browser_e2e.py`) running against an isolated `uvicorn` instance on an ephemeral port.
- Isolated smoke test suite (`tests/test_smoke.py`) and project-wide BDD workflow test suite (`tests/test_bdd_workflows.py`).
- Expected failure-path unit tests across `tests/test_db.py`, `tests/test_ui.py`, and `tests/test_wol.py`.
- Phase 5 MCP server registry TDD unit and BDD test suites (`tests/test_mcp_servers.py`, `tests/test_mcp_bdd.py`).

### Fixed
- **Notebook `save_notebook_source` Built-in Tool:**
  - Added `save_notebook_source` (`save_notebook_source_tool` in `src/llm_proxy/ui/builtin_tools.py`) to Notebook-scoped chats so asking the LLM to save content to Sources persists a searchable document in the Sources pane (with `tool.save_notebook_source` audit logging) instead of falling back to `save_notebook_note`.
- **Chat & Notebook Streaming Resume on Page Refresh:**
  - Added `data-streaming-message-id`, `.chat-turn-header` status badges, and `.chat-thinking` panels to `_notebooks_panel.html` so refreshing a streaming Notebook chat resumes the live SSE stream, and added null guards for `thinkingDetails`/`thinkingPre` in `src/llm_proxy/static/ui.js`.
  - Updated `src/llm_proxy/static/ui.js` to synchronize the browser URL via `history.replaceState` on `event: conversation` and `#notebook-chat-select` changes, and bumped `ui.js?v=2` in `src/llm_proxy/templates/base.html`.
  - Updated `ChatStreamManager` and `/ui/chat/stream/{message_id}` to replay `sources` and active `tool_approval` events on resume, report `stopped`/`failed` terminal states accurately, and emit `Cache-Control: no-cache` / `X-Accel-Buffering: no` headers on chat SSE streams.
- **Destructive Action Confirmation Gates & Approval Preview:**
  - Enforced non-empty `hx-confirm` confirmation prompts across all destructive HTMX actions (notebooks in both header and sidebar, sources, notes, chats, messages, MCP servers, nodes, instances, power leases, and batch job cancellation) with a template-wide invariant test (`tests/test_ui.py`) and Chromium Playwright dialog tests (`tests/test_browser_e2e.py`), and bumped `ui.css?v=3` / `ui.js?v=3` in `src/llm_proxy/templates/base.html`.
  - Updated `preview_notebook_source_patch` (`src/llm_proxy/ui/builtin_tools.py`) and `ChatTurnRunner` (`src/llm_proxy/ui/chat_runner.py`) to render a bounded line-by-line fallback diff preview when a target Notebook source is missing or `old_text` is non-unique.
  - Included `(source_id=N)` database IDs alongside `[idx]` citation markers in Notebook prompt/search blocks (`src/llm_proxy/notebooks_rag.py`), added available-source ID hints to `read_notebook_source`/`patch_notebook_source`/approval preview errors (`src/llm_proxy/ui/builtin_tools.py`), and surfaced inline error/denied output snippets in the `Tools used (N)` UI trace list (`src/llm_proxy/static/ui.js`, `ui.js?v=4`).
  - Added `use_last_assistant_message` support to `save_notebook_note` and `save_notebook_source` (`src/llm_proxy/ui/builtin_tools.py`), bounded 1-retry recovery on upstream HTTP 500 malformed tool-call JSON errors (`src/llm_proxy/ui/chat_runner.py`), and 1-click **Copy** / **Save Note** buttons (`POST /ui/partials/notebooks/{id}/notes/from-message/{message_id}`) on Notebook assistant turns (`src/llm_proxy/templates/_notebooks_panel.html`, `src/llm_proxy/ui/routes_notebooks.py`).

### Changed
- Added `playwright` dev dependency (`pyproject.toml`, `uv.lock`) and installed Chromium in the `test` stage of `Dockerfile`.

## [0.1.2] - 2026-12-12

### Fixed
- **Notebook `save_notebook_source` Built-in Tool:**
  - Added `save_notebook_source` (`save_notebook_source_tool` in `src/llm_proxy/ui/builtin_tools.py`) to Notebook-scoped chats so asking the LLM to save content to Sources persists a searchable document in the Sources pane (with `tool.save_notebook_source` audit logging) instead of falling back to `save_notebook_note`.
- **Chat & Notebook Streaming Resume on Page Refresh:**
  - Added `data-streaming-message-id`, `.chat-turn-header` status badges, and `.chat-thinking` panels to `_notebooks_panel.html` so refreshing a streaming Notebook chat resumes the live SSE stream, and added null guards for `thinkingDetails`/`thinkingPre` in `src/llm_proxy/static/ui.js`.
  - Updated `src/llm_proxy/static/ui.js` to synchronize the browser URL via `history.replaceState` on `event: conversation` and `#notebook-chat-select` changes, and bumped `ui.js?v=2` in `src/llm_proxy/templates/base.html`.
  - Updated `ChatStreamManager` and `/ui/chat/stream/{message_id}` to replay `sources` and active `tool_approval` events on resume, report `stopped`/`failed` terminal states accurately, and emit `Cache-Control: no-cache` / `X-Accel-Buffering: no` headers on chat SSE streams.
- **Destructive Action Confirmation Gates & Approval Preview:**
  - Enforced non-empty `hx-confirm` confirmation prompts across all destructive HTMX actions (notebooks in both header and sidebar, sources, notes, chats, messages, MCP servers, nodes, instances, power leases, and batch job cancellation) with a template-wide invariant test (`tests/test_ui.py`) and Chromium Playwright dialog tests (`tests/test_browser_e2e.py`), and bumped `ui.css?v=3` / `ui.js?v=3` in `src/llm_proxy/templates/base.html`.
  - Updated `preview_notebook_source_patch` (`src/llm_proxy/ui/builtin_tools.py`) and `ChatTurnRunner` (`src/llm_proxy/ui/chat_runner.py`) to render a bounded line-by-line fallback diff preview when a target Notebook source is missing or `old_text` is non-unique.
  - Included `(source_id=N)` database IDs alongside `[idx]` citation markers in Notebook prompt/search blocks (`src/llm_proxy/notebooks_rag.py`), added available-source ID hints to `read_notebook_source`/`patch_notebook_source`/approval preview errors (`src/llm_proxy/ui/builtin_tools.py`), and surfaced inline error/denied output snippets in the `Tools used (N)` UI trace list (`src/llm_proxy/static/ui.js`, `ui.js?v=4`).
  - Added `use_last_assistant_message` support to `save_notebook_note` and `save_notebook_source` (`src/llm_proxy/ui/builtin_tools.py`), bounded 1-retry recovery on upstream HTTP 500 malformed tool-call JSON errors (`src/llm_proxy/ui/chat_runner.py`), and 1-click **Copy** / **Save Note** buttons (`POST /ui/partials/notebooks/{id}/notes/from-message/{message_id}`) on Notebook assistant turns (`src/llm_proxy/templates/_notebooks_panel.html`, `src/llm_proxy/ui/routes_notebooks.py`).

### Changed
- Added inline docstrings to remaining public methods across `net.py`, `ui/chat_service.py`, and `ui/status_cache.py` for full `AGENTS.md` compliance.

## [0.1.1] - 2026-12-12

### Added
- `AGENTS.md` development workflow, TDD/gating, version-verification, docstring/diagram, and FOSS engineering standards.
- `CHANGELOG.md` following Keep a Changelog and Semantic Versioning.

### Fixed
- **Notebook `save_notebook_source` Built-in Tool:**
  - Added `save_notebook_source` (`save_notebook_source_tool` in `src/llm_proxy/ui/builtin_tools.py`) to Notebook-scoped chats so asking the LLM to save content to Sources persists a searchable document in the Sources pane (with `tool.save_notebook_source` audit logging) instead of falling back to `save_notebook_note`.
- **Chat & Notebook Streaming Resume on Page Refresh:**
  - Added `data-streaming-message-id`, `.chat-turn-header` status badges, and `.chat-thinking` panels to `_notebooks_panel.html` so refreshing a streaming Notebook chat resumes the live SSE stream, and added null guards for `thinkingDetails`/`thinkingPre` in `src/llm_proxy/static/ui.js`.
  - Updated `src/llm_proxy/static/ui.js` to synchronize the browser URL via `history.replaceState` on `event: conversation` and `#notebook-chat-select` changes, and bumped `ui.js?v=2` in `src/llm_proxy/templates/base.html`.
  - Updated `ChatStreamManager` and `/ui/chat/stream/{message_id}` to replay `sources` and active `tool_approval` events on resume, report `stopped`/`failed` terminal states accurately, and emit `Cache-Control: no-cache` / `X-Accel-Buffering: no` headers on chat SSE streams.
- **Destructive Action Confirmation Gates & Approval Preview:**
  - Enforced non-empty `hx-confirm` confirmation prompts across all destructive HTMX actions (notebooks in both header and sidebar, sources, notes, chats, messages, MCP servers, nodes, instances, power leases, and batch job cancellation) with a template-wide invariant test (`tests/test_ui.py`) and Chromium Playwright dialog tests (`tests/test_browser_e2e.py`), and bumped `ui.css?v=3` / `ui.js?v=3` in `src/llm_proxy/templates/base.html`.
  - Updated `preview_notebook_source_patch` (`src/llm_proxy/ui/builtin_tools.py`) and `ChatTurnRunner` (`src/llm_proxy/ui/chat_runner.py`) to render a bounded line-by-line fallback diff preview when a target Notebook source is missing or `old_text` is non-unique.
  - Included `(source_id=N)` database IDs alongside `[idx]` citation markers in Notebook prompt/search blocks (`src/llm_proxy/notebooks_rag.py`), added available-source ID hints to `read_notebook_source`/`patch_notebook_source`/approval preview errors (`src/llm_proxy/ui/builtin_tools.py`), and surfaced inline error/denied output snippets in the `Tools used (N)` UI trace list (`src/llm_proxy/static/ui.js`, `ui.js?v=4`).
  - Added `use_last_assistant_message` support to `save_notebook_note` and `save_notebook_source` (`src/llm_proxy/ui/builtin_tools.py`), bounded 1-retry recovery on upstream HTTP 500 malformed tool-call JSON errors (`src/llm_proxy/ui/chat_runner.py`), and 1-click **Copy** / **Save Note** buttons (`POST /ui/partials/notebooks/{id}/notes/from-message/{message_id}`) on Notebook assistant turns (`src/llm_proxy/templates/_notebooks_panel.html`, `src/llm_proxy/ui/routes_notebooks.py`).

### Changed
- Overhauled `README.md` with a Mermaid architecture diagram, Quick Start secret-generation steps, configuration table, project layout, and verification commands.

## [0.1.0] - 2026-12-12

### Added
- OpenAI-compatible `/v1/*` proxy with Wake-on-LAN, TCP port-22 pre-checks, DB activity leases, and idle SSH power-off.
- 1:N node-to-instance management with Fernet/HKDF-encrypted upstream API keys, `/v1/models` syncing, and model ID sanitization.
- Persistent HTMX + Jinja2 chat dashboard with SSE streaming, reconnect resume, rolling context compaction, inline node status badges, message edit/regenerate/delete, and Markdown/JSON export.
- Procrastinate (`llm_batch`) background worker with shared PostgreSQL advisory-lock concurrency slots, pagination, retry, and cancel controls.
- Side-bar / composer polish, inline node status badges (`Waking` / `Online` / `Sleeping`), consolidated `Export` dropdown, and `SECURITY.md` / MIT `LICENSE`.
- Security hardening (CSP/CSRF, trusted-proxy auth, rate limiting, audit log, URL/IP/path error scrubbing, placeholder-secret rejection) and WCAG 2.1 AA accessibility support.

[0.4.1]: https://github.com/KimVNguyen/llm_proxy/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/KimVNguyen/llm_proxy/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/KimVNguyen/llm_proxy/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/KimVNguyen/llm_proxy/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/KimVNguyen/llm_proxy/releases/tag/v0.1.0

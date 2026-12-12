# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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

### Changed
- Added `playwright` dev dependency (`pyproject.toml`, `uv.lock`) and installed Chromium in the `test` stage of `Dockerfile`.

## [0.1.2] - 2026-12-12

### Changed
- Added inline docstrings to remaining public methods across `net.py`, `ui/chat_service.py`, and `ui/status_cache.py` for full `AGENTS.md` compliance.

## [0.1.1] - 2026-12-12

### Added
- `AGENTS.md` development workflow, TDD/gating, version-verification, docstring/diagram, and FOSS engineering standards.
- `CHANGELOG.md` following Keep a Changelog and Semantic Versioning.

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

[0.4.0]: https://github.com/KimVNguyen/llm_proxy/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/KimVNguyen/llm_proxy/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/KimVNguyen/llm_proxy/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/KimVNguyen/llm_proxy/releases/tag/v0.1.0

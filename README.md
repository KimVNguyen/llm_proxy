# llm-proxy

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Standalone **FastAPI + PostgreSQL + Procrastinate** Wake-on-LAN proxy, durable batch queue, and stateless **Jinja2 + HTMX** chat/operations dashboard for sleeping GPU LLM nodes.

---

## Architecture

```mermaid
flowchart LR
    Client["OpenAI Clients (/v1/*)\n& Browser (/ui/*)"] --> Server["FastAPI Server\n(Auth, CSP/CSRF, Rate Limit)"]
    Server --> Dispatch["Shared Dispatch\n(Queue, DB Advisory Slot, Lease)"]
    Dispatch --> Power["PowerManager\n(WoL UDP, Port-22 Check, SSH Gate)"]
    Power --> GPU["GPU Nodes (1:N Instances)\nllama-server / vLLM / Ollama"]
    Server --> DB[("PostgreSQL 16\nNodes, Instances, Requests,\nLeases, Chat, Notebooks, Workspaces")]
    Server --> Sandbox["sandbox Sidecar\n(File CRUD, Grep, PTY)"]
    Server --> Browser["browser-sandbox Sidecar\n(Stealth Camoufox)"]
    Server --> Queue["Procrastinate (llm_batch / llm_notebooks)"]
    Queue --> Worker["Batch Worker"]
    Worker --> Dispatch
    Worker --> DB
```

### Tool-Calling Execution Pipeline

```mermaid
flowchart LR
    Lease["Acquire Power Lease"] --> RoundSlot["Acquire Per-Round GPU Slot"]
    RoundSlot --> LLM["Upstream Inference / Compaction"]
    LLM --> ReleaseSlot["Release GPU Slot"]
    ReleaseSlot --> Calls{"LLM tool_calls?"}
    Calls -- "Yes" --> Preval["Single-Pass Prevalidate + Diff Preview"]
    Preval --> ReadBatch["Read-only Built-ins (Concurrent asyncio.gather)"]
    Preval --> WriteBatch["Write & Patch Tools (Interactive Approval / Feedback)"]
    WriteBatch --> FastCheck{"Fast Finish Enabled?"}
    FastCheck -- "Yes (Terminal Write Only)" --> Done["Emit Receipt & Finish Turn"]
    FastCheck -- "No / Mixed Tools" --> Compact["Compact Completed Args (<applied N chars>)"]
    ReadBatch --> Compact
    Compact --> RoundSlot
    Calls -- "No" --> Done
```

---

## Features

- **Wake-on-LAN & Idle Power Management:** Wakes sleeping GPU nodes via UDP magic packets (with TCP port-22 pre-check and retry loop), holds PostgreSQL activity leases during active sessions/turns, and powers off idle nodes over SSH when no active leases or established SSH sessions remain.
- **1:N Nodes & LLM Instances:** Manage multiple backend instances (`llama-server`, `vLLM`, Ollama, etc.) per physical node with Fernet/HKDF-encrypted upstream API keys, `/v1/models` metadata sync, context-length detection, and sanitized model identifiers.
- **Interactive Chat UI & Rolling Compaction:** Persistent multi-turn chat interface with SSE streaming, reconnect resume (`/ui/chat/stream/{message_id}`), live inline node status badges (`Waking` / `Online` / `Sleeping`), rolling context compaction, message edit/regenerate/delete, and Markdown/JSON export.
- **OpenAI-Compatible Pass-Through:** Proxies `/v1/*` requests (streaming and non-streaming) with bounded per-instance queues, PostgreSQL advisory-lock concurrency slots shared between `server` and `worker`, upstream model ID mapping, and request/response logging.
- **Durable Batch Queue:** Enqueues offline/batch OpenAI requests onto Procrastinate (`llm_batch`) executed by a dedicated `worker` service with pagination, retry, and cancel controls in the UI.
- **Notebooks Workspace (Gemini / NotebookLM-style):** Dedicated 3-pane **Notebooks** workspace with hardened `.md`/`.txt`/`.pdf` source uploads (`pypdf`), per-source enable/disable checkboxes, hybrid `pgvector` + `tsvector` RRF retrieval, `[1]`/`[2]` grounded citations, multi-chat Notebook threads (`+ New Chat`, thread switcher, moving chats to/from Notebooks, and saving chat transcripts as searchable sources), and one-click **Summarize** / **FAQ** / **Briefing** studio notes.
- **Coding Agent Workspace IDE & Isolated Sidecars:** Dedicated **IDE** activity view (`Chats` → `Notebooks` → `IDE` with per-section search) featuring a multi-tab Monaco editor with auto-syncing file tree, sandboxed PTY terminal (`sandbox` sidecar), `ruff` diagnostics (`Problems` tab), Git shadow-ref checkpoints, `Build` / `Plan` / `Ask` agent modes, `AGENTS.md` + Core Rule #1 prompt builder, clipboard image paste & multimodal vision attachments, **Settings → IDE** Command Whitelist with inline editing and per-segment `&&`-chain wildcard evaluation, and URL state persistence across browser refresh.
- **MCP & Built-in Harness Tools:** Register external MCP tool servers (`streamable_http`, `sse`, and setting-gated `stdio`) with Fernet-encrypted API keys, SSRF/command validation, tool discovery sync (`tools/list`), and per-server `allowed_tools` allowlists—plus built-in Harness toggles for workspace-jailed **Files & Patch** (`list_files`, `grep_search`, `read_file`, `patch_file`, `write_file`, `delete_file`, `move_file`, `search_codebase`), env-scrubbed **Terminal** (`run_command`), SSRF-safe **Web Search & Stealth Browser** (`web_search`, `fetch_url`, `browser_extract` via DuckDuckGo/SearXNG/Brave/Tavily + Camoufox `browser-sandbox` with 5-layer prompt-injection quarantine), and active **Notebook** tools inside a bounded multi-round loop supporting both OpenAI `tool_calls` and inline Qwen XML/JSON `<tool_call>` blocks across `content` and `reasoning_content`.
- **Security & Accessibility:** Bearer API-key auth, optional trusted-proxy SSO (`X-Auth-Request-User`/`Email`) + CSRF guards, rate limiting, audit logging (`llm_audit_log`), URL/IP/path error scrubbing, strict CSP (`script-src 'self'`), and WCAG 2.1 AA keyboard/screen-reader support.

---

## Quick Start

1. **Create your `.env` file** from `.env.example` and generate strong random secrets (`POSTGRES_PASSWORD`, `LLM_PROXY_API_KEY`, `LLM_PROXY_ENCRYPTION_KEY`):

   ```bash
   cp .env.example .env
   openssl rand -base64 32
   ```

   Update `DATABASE_URL` in `.env` to use your generated `POSTGRES_PASSWORD`.

2. **Start the stack (`db`, `server`, `worker`):**

   ```bash
   docker compose up -d --build
   ```

   Or run `server` alone alongside `db`:

   ```bash
   docker compose up -d --build server
   ```

3. **Verify health & readiness:**

   ```bash
   curl http://127.0.0.1:8004/healthz
   curl http://127.0.0.1:8004/readyz
   ```

> [!IMPORTANT]
> When exposing `llm-proxy` beyond localhost, terminate TLS at a trusted reverse proxy and enable `Strict-Transport-Security` (HSTS). See [SECURITY.md](SECURITY.md) for hardening, key-rotation, and SSH forced-command setup.

---

## Configuration

Every supported setting is documented in [.env.example](.env.example) and validated by [config.py](src/llm_proxy/config.py). Key variables:

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string (required by Compose) |
| `POSTGRES_PASSWORD` | PostgreSQL container password (required by Compose) |
| `LLM_PROXY_API_KEY` | Bearer token for `/api/*` and `/v1/*` (also fallback encryption key) |
| `LLM_PROXY_ENCRYPTION_KEY` | Dedicated secret for HKDF-SHA256 Fernet encryption of instance keys |
| `LLM_PROXY_HOST` / `LLM_PROXY_PORT` | Bind address and port (default `0.0.0.0:8004`) |
| `UI_MOUNT_PATH` | Dashboard URL prefix (default `/ui`) |
| `UI_REQUIRE_AUTH`, `UI_TRUSTED_PROXIES`, `UI_ALLOWED_USERS` | Dashboard auth (Bearer or trusted reverse-proxy SSO; hides `/docs` & `/openapi.json` when enabled) |
| `ALLOW_LOOPBACK_UPSTREAMS`, `UPSTREAM_ALLOWED_CIDRS` | Loopback toggle (`false` default) and connect-time upstream CIDR allowlist |
| `MAX_REQUEST_BODY_BYTES`, `MAX_UI_BODY_BYTES`, `RATE_LIMIT_*` | Request body limits and per-client token-bucket rate limits |
| `REQUEST_LOG_RETENTION_DAYS`, `REQUEST_LOG_MAX_ROWS`, `REQUEST_LOG_STORE_CONTENT` | Request log pruning bounds and optional payload redaction |
| `SSH_IDENTITY_FILE`, `SSH_KNOWN_HOSTS_FILE`, `SSH_CONFIG_FILE`, `SSH_STRICT_HOST_KEY_CHECKING` | Mounted SSH key/config/known_hosts paths and strict host-key checks (pair with [ssh_poweroff_gate.sh](scripts/ssh_poweroff_gate.sh)) |
| `BOOT_TIMEOUT_SECONDS`, `DEFAULT_BROADCAST_IP`, `IDLE_CHECK_INTERVAL_SECONDS`, `LEASE_TTL_SECONDS`, `LEASE_HEARTBEAT_SECONDS` | Wake-on-LAN and lease timing parameters |
| `WORKER_CONCURRENCY` | Procrastinate concurrency for batch job execution |
| `MCP_ALLOW_STDIO`, `MCP_TOOL_TIMEOUT_SECONDS`, `MCP_MAX_TOOL_ROUNDS` | Optional `stdio` MCP subprocess toggle (`false` default), per-call timeout, and max tool-calling rounds |
| `MEMORY_EMBEDDING_MODEL`, `MEMORY_TOP_K`, `MEMORY_MAX_CHARS` | Optional `/v1/embeddings` model for semantic RRF retrieval, top-K cap, and injected prompt character budget |
| `NOTEBOOK_SMART_CHUNKING_MODE`, `NOTEBOOK_CHUNKING_MODEL`, `NOTEBOOK_SMART_CHUNK_WINDOW_TOKENS` | Background LLM logical chunking mode (`auto` default wakes sleeping GPU via Procrastinate, `manual`, or `off`), optional model override, and block-window token budget |
| `AGENT_WORKSPACE_HOST_PATH`, `AGENT_WORKSPACE_ROOT`, `AGENT_ALLOW_TERMINAL`, `AGENT_REQUIRE_TOOL_APPROVAL`, `AGENT_COMMAND_TIMEOUT_SECONDS`, `AGENT_COMPACTION_MODEL` | Compose host mount for `/workspace`, workspace jail path, terminal toggle (`false` default), interactive approval prompt (`true` default), command timeout, and optional local compaction model |
| `SANDBOX_URL`, `SANDBOX_AUTH_SECRET`, `BROWSER_SANDBOX_URL`, `BROWSER_SANDBOX_AUTH_SECRET` | Internal sidecar URLs and HMAC-SHA256 secrets for the isolated `sandbox` (code/PTY) and `browser-sandbox` (Camoufox) containers |
| `WEB_SEARCH_PROVIDER`, `WEB_SEARCH_URL`, `WEB_SEARCH_API_KEY`, `WEB_SEARCH_CACHE_TTL_SECONDS`, `WEB_SEARCH_CACHE_MAX_ENTRIES` | Built-in `web_search` provider (`duckduckgo` default in Compose, `brave`, `searxng`, `tavily`, or `none`), API key/URL, and bounded TTL result cache |

---

## Project Layout

- `src/llm_proxy/models.py`: Domain models, exception hierarchy, and shared normalization/scrubbing helpers (`normalize_mac`, `sanitize_model_name`, `sanitize_error_text`, `public_error_message`).
- `src/llm_proxy/app_state.py`: Typed `AppState` container and `AppStateDep` FastAPI dependency provider.
- `src/llm_proxy/security.py` & `src/llm_proxy/middleware.py`: Auth, trusted-proxy identity, CSRF guards, audit-actor resolution, security headers, body limits, and rate limiting.
- `src/llm_proxy/dispatch.py` & `src/llm_proxy/catalog.py`: Shared upstream queue/slot/lease/wake dispatch pipeline and unified model catalog/matching.
- `src/llm_proxy/upstream.py`: Upstream target resolution (URL, decrypted Bearer key, upstream model ID mapping) and SSE framing/parsing.
- `src/llm_proxy/db/`: PostgreSQL repository package (`schema.py`, `nodes.py`, `requests.py`, `chat.py`, `mcp.py`, `notebooks.py`, `selector.py`).
- `src/llm_proxy/routes/`: API routers (`nodes.py`, `mcp.py`, `notebooks.py`, `openai_proxy.py`, `sessions.py`, `batch.py`).
- `src/llm_proxy/ui/`: Dashboard package (`chat_service.py`, `chat_runner.py`, `chat_runner_helpers.py`, `mcp_tools.py`, `builtin_tools.py`, `patch_engine.py`, `policy_engine.py`, `prompt_builder.py`, `prompt_guard.py`, `agent_engine.py`, `workspace_tools.py`, `web_tools.py`, `notebook_tools.py`, `status_cache.py`, `controller.py`, `routes_chat.py`, `routes_workspaces.py`, `routes_mcp.py`, `routes_notebooks.py`, `routes_notebooks_notes.py`, `routes_nodes.py`, `routes_logs.py`).
- `src/llm_proxy/sandbox/` & `src/llm_proxy/browser_sandbox/`: Isolated code/PTY sidecar and Camoufox stealth browser sidecar with HMAC-SHA256 auth, circuit breakers, SSRF blocking, and Git shadow-ref checkpoints.
- `src/llm_proxy/mcp_client.py`: JSON-RPC 2.0 MCP client (`streamable_http`, `sse`, gated `stdio`).
- `src/llm_proxy/notebooks_rag.py` & `src/llm_proxy/notebooks_chunking.py`: Hardened upload extractor (`.md`/`.txt`/`.pdf`), structure-aware chunker, and hybrid `tsvector` + `pgvector` RRF retriever.
- `src/llm_proxy/templates/`: Jinja2 + HTMX partials including shared turn rendering (`_chat_turn_body.html`), Workspace IDE (`_workspace_panel.html`), targeted Notebook Studio/Notes/Sources sidebar swaps (`_notebook_right_sidebar.html`), and chat/operations panels.
- `src/llm_proxy/static/`: Modular UI scripts (`ui_sse.js`, `ui_markdown.js`, `ui_panels.js`, `ui_chat_cards.js`, `ui_workspace.js`, `ui_monaco.js`, `ui.js`), dark-workspace stylesheet (`ui.css`), vendored htmx `2.0.4` (`htmx.min.js`, `sha256:e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447`), and vendored `monaco-editor` `0.58.0` (`vendor/monaco/0.58.0/`, MIT, npm tarball `sha256:253af1cef64c21ada6743ab7b6786116fa00e30a0a42107f860e7a745d0ebfde`).
- `src/llm_proxy/wol.py`, `ssh.py`, `health.py`, `model_sync.py`, `worker.py`, `server.py`, `crypto.py`, `config.py`.

---

## Endpoints

- **Dashboard UI:** `http://<host>:8004/ui/` (Chats, Notebooks, Workspace IDE, Settings: General / IDE / Nodes & Power / Request Log / Batch Queue / Processing Queues / MCP Tools)
- **Health & Readiness checks:** `http://<host>:8004/healthz`, `http://<host>:8004/readyz`
- **API docs (when `UI_REQUIRE_AUTH=false`):** `http://<host>:8004/docs`
- **OpenAI proxy (Bearer auth):** `ALL /v1/{path}`
- **Nodes & Instances API (Bearer auth):** `GET/PUT/DELETE /api/nodes`, `POST /api/nodes/{node_name}/wake`, `GET /api/nodes/{node_name}/status`, `GET/PUT/DELETE /api/instances`, `POST /api/instances/sync`, `POST /api/instances/{instance_name}/sync`
- **MCP Servers API (Bearer auth):** `GET/PUT/DELETE /api/mcp-servers`
- **Notebooks API (Bearer auth):** `GET/POST/PATCH/DELETE /api/notebooks`, `POST/PATCH/DELETE /api/notebooks/{id}/sources`, `POST /api/notebooks/{id}/sources/upload`, `POST /api/notebooks/{id}/sources/{source_id}/reindex`, `POST /api/notebooks/{id}/sources/from-chat/{conversation_id}`, `POST/DELETE /api/notebooks/{id}/chats/{conversation_id}`, `POST/DELETE /api/notebooks/{id}/notes`
- **Sessions API (Bearer auth):** `POST/GET /api/sessions`, `POST /api/sessions/{session_id}/heartbeat`, `DELETE /api/sessions/{session_id}`
- **Batch Queue API (Bearer auth):** `POST /api/batch/jobs`, `GET /api/batch/jobs/{job_id}`

---

## Development, Testing & Security

See [AGENTS.md](AGENTS.md) for contributor/agent workflow rules and [CHANGELOG.md](CHANGELOG.md) for release history.

Run linting, the test suite, and dependency vulnerability audits inside the isolated `test` container profile:

```bash
docker compose --profile test run --rm test ruff check src tests
docker compose --profile test run --rm test pytest -q
docker compose --profile test run --rm test sh -c "uv export --frozen --no-hashes -o /tmp/req.txt && uvx pip-audit -r /tmp/req.txt"
```

---

## License

Licensed under the [MIT License](LICENSE).

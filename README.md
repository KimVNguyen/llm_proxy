# llm-proxy

Standalone FastAPI + PostgreSQL + Procrastinate proxy and stateless Jinja2 + HTMX dashboard in front of sleeping GPU LLM nodes.

## Features

- **Wake-on-LAN & Idle Power Management:** Automatically wakes sleeping GPU nodes via UDP magic packets (with TCP port-22 pre-check and retry loop), holds DB activity leases during work, and gracefully powers off idle nodes over SSH when no active leases or established SSH sessions remain.
- **1:N Nodes & LLM Instances:** Associate multiple backend servers (`llama-server`, `vLLM`, Ollama, etc.) per physical GPU node with encrypted upstream API keys (`Fernet`), `/v1/models` syncing, context-length detection, and sanitized model identifiers.
- **Interactive Chat UI & Rolling Compaction:** Persistent multi-turn chat interface with SSE streaming, client-reconnect resume (`/ui/chat/stream/{message_id}`), responsive mobile/desktop layout, and rolling context compaction.
- **OpenAI-Compatible Pass-Through:** Proxies `/v1/*` requests (streaming and non-streaming) with bounded per-instance queues, upstream model ID mapping, and Postgres request/response logging.
- **Durable Batch Queue:** Enqueues offline/batch OpenAI requests onto Procrastinate (`llm_batch`) executed by a dedicated `worker` service with wake + lease coordination.

## Configuration

Copy `.env.example` to `.env` and populate strong random secrets (`POSTGRES_PASSWORD`, `DATABASE_URL`, `LLM_PROXY_API_KEY`, `LLM_PROXY_ENCRYPTION_KEY`):

```bash
cp .env.example .env
openssl rand -base64 32
```

When exposing `llm-proxy` outside localhost, terminate TLS at a trusted reverse proxy and enable `Strict-Transport-Security` (HSTS). See [SECURITY.md](SECURITY.md) for deployment hardening and key-rotation guidance.

Key environment variables:
- `DATABASE_URL`: PostgreSQL connection string.
- `LLM_PROXY_API_KEY`: Bearer token required for `/api/*` and `/v1/*` endpoints (also fallback key if `LLM_PROXY_ENCRYPTION_KEY` is unset).
- `LLM_PROXY_ENCRYPTION_KEY`: Dedicated secret used to derive the HKDF-SHA256 Fernet key for encrypted upstream instance API keys.
- `LLM_PROXY_HOST` / `LLM_PROXY_PORT` / `UI_MOUNT_PATH`: Bind address, port (default `8004`), and UI mount prefix (default `/ui`).
- `UI_REQUIRE_AUTH`, `UI_TRUSTED_PROXIES`, `UI_ALLOWED_USERS`: Optional app-level UI auth accepting Bearer `LLM_PROXY_API_KEY` or `X-Auth-Request-User`/`Email` strictly from trusted reverse-proxy CIDRs (also hides `/docs` & `/openapi.json` when enabled).
- `ALLOW_LOOPBACK_UPSTREAMS`, `UPSTREAM_ALLOWED_CIDRS`: Loopback toggle (`false` by default) and connect-time upstream IP allowlist (defaults to RFC1918 + Tailscale CGNAT + IPv6 ULA).
- `MAX_REQUEST_BODY_BYTES`, `MAX_UI_BODY_BYTES`, `RATE_LIMIT_API_PER_MINUTE`, `RATE_LIMIT_UI_PER_MINUTE`: Request body limits and per-client token-bucket rate limits.
- `SSH_IDENTITY_FILE`, `SSH_KNOWN_HOSTS_FILE`, `SSH_CONFIG_FILE`, `SSH_STRICT_HOST_KEY_CHECKING`: Minimal mounted SSH key/config/known_hosts paths and strict host-key verification. See [ssh_poweroff_gate.sh](scripts/ssh_poweroff_gate.sh) for restricting a dedicated key in remote `authorized_keys` (`restrict,command="/usr/local/bin/ssh_poweroff_gate.sh"`).
- `BOOT_TIMEOUT_SECONDS`, `DEFAULT_BROADCAST_IP`, `IDLE_CHECK_INTERVAL_SECONDS`, `LEASE_TTL_SECONDS`, `LEASE_HEARTBEAT_SECONDS`: Wake-on-LAN and lease timing parameters.
- `WORKER_CONCURRENCY`: Procrastinate concurrency for batch job execution.

## Architecture Overview

- `src/llm_proxy/models.py`: Domain Pydantic models, exception hierarchy, and shared normalization/validation helpers (`normalize_mac`, `sanitize_model_name`, `sanitize_error_text`, `normalize_instance_model_catalog`, `compute_seconds_until_idle`, payload validators).
- `src/llm_proxy/app_state.py`: Typed `AppState` container and `AppStateDep` FastAPI dependency provider.
- `src/llm_proxy/security.py`: Bearer API-key validation, trusted reverse-proxy identity checks, CSRF guards, and audit-actor resolution.
- `src/llm_proxy/protocols.py`: `DatabaseProtocol` and `PowerManagerProtocol` structural interfaces.
- `src/llm_proxy/dispatch.py` & `src/llm_proxy/catalog.py`: Shared upstream queue/slot/lease/wake dispatch pipeline and unified model catalog/matching.
- `src/llm_proxy/upstream.py`: Shared upstream target resolution (URL, decrypted Bearer key, upstream model ID mapping) and SSE framing/parsing helpers.
- `src/llm_proxy/db/`: PostgreSQL repository package (`schema.py`, `nodes.py`, `requests.py`, `chat.py`, `selector.py`).
- `src/llm_proxy/routes/`: API routers (`nodes.py`, `openai_proxy.py`, `sessions.py`, `batch.py`).
- `src/llm_proxy/ui/`: Dashboard package (`chat_service.py`, `chat_runner.py`, `status_cache.py`, `controller.py`, `routes_chat.py`, `routes_nodes.py`, `routes_logs.py`).
- `src/llm_proxy/static/htmx.min.js`: Vendored htmx `2.0.4` (`sha256:e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447`).
- `src/llm_proxy/wol.py`, `src/llm_proxy/ssh.py`, `src/llm_proxy/health.py`, `src/llm_proxy/model_sync.py`, `src/llm_proxy/worker.py`, `src/llm_proxy/server.py`, `src/llm_proxy/crypto.py`, `src/llm_proxy/config.py`.

## Running with Docker Compose

Start the full stack (`db`, `server`, `worker`):

```bash
docker compose up -d --build
```

Or run `server` alone alongside `db`:

```bash
docker compose up -d --build server
```

## Endpoints

- **Dashboard UI:** `http://<host>:8004/ui/` (Chat default, Nodes & Power, Request Log, Batch Queue)
- **Health check:** `http://<host>:8004/healthz`
- **API docs:** `http://<host>:8004/docs`
- **OpenAI proxy (Bearer auth):** `ALL /v1/{path}`
- **Nodes & Instances API (Bearer auth):** `GET/PUT/DELETE /api/nodes`, `POST /api/nodes/{node_name}/wake`, `GET /api/nodes/{node_name}/status`, `GET/PUT/DELETE /api/instances`, `POST /api/instances/sync`, `POST /api/instances/{instance_name}/sync`
- **Sessions API (Bearer auth):** `POST/GET /api/sessions`, `POST /api/sessions/{session_id}/heartbeat`, `DELETE /api/sessions/{session_id}`
- **Batch Queue API (Bearer auth):** `POST /api/batch/jobs`, `GET /api/batch/jobs/{job_id}`

## Running Tests & Linting

Run lint checks and the unit test suite inside the isolated `test` container profile:

```bash
docker compose --profile test run --rm test ruff check src tests
docker compose --profile test run --rm test pytest -q
```

## License

Licensed under the [MIT License](LICENSE).

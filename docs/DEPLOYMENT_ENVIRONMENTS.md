# Coding Agent Architecture & Multi-Environment Deployment Guide

This guide documents the unified **Chat + Notebooks + Coding Agent** architecture in `llm-proxy` and the promotion path across **`dev`**, **`non-prod`**, and **`prod`** environments.

## System Architecture

```mermaid
flowchart LR
    User["User Browser (Tailscale)"] -->|"HTTPS / WS (Single-Use Ticket)"| Server["llm-proxy-server (:8004)"]
    Server -->|"SQL + pgvector"| DB["PostgreSQL 16 + pgvector (:5435)"]
    Server -->|"Procrastinate Jobs"| Worker["llm-proxy-worker"]
    Worker --> DB
    Server -->|"HMAC-SHA256"| Sandbox["sandbox (:8091, cap_drop: ALL, offline)"]
    Server -->|"HMAC-SHA256"| Browser["browser-sandbox (:8092, Camoufox + xvfb, no /workspace)"]
    Server -->|"OpenAI /v1/chat/completions"| Strata["Strata GPU Node (amdmik:8080, Qwen 4 MoE Vision)"]
    Server -->|"Local Compaction & Prompt Guard"| Gemma["llama-chunker (bosgame:8089, Gemma 4 E2B CPU)"]
    Server -->|"Local Embeddings"| Embed["llama-embed (bosgame:8088, embeddinggemma-2)"]
```

## Security & Isolation Boundaries

- **Code Sandbox (`sandbox`, `--profile sandbox`)**: Runs non-root (`1000:1000`) with `cap_drop: ALL`, `read_only: true`, `no-new-privileges`, `mem_limit: 2g`, `pids_limit: 256`, and HMAC-SHA256 request authentication (`SANDBOX_AUTH_SECRET`). Zero access to PostgreSQL or SSH keys.
- **Stealth Browser Sandbox (`browser-sandbox`, `--profile browser`)**: Runs `camoufox[geoip]` + `xvfb` with `accept_downloads=False`, SSRF/DNS-rebinding `page.route` blocking, `blocked_captcha` reporting (never bypasses CAPTCHAs), and **zero `/workspace` mount**.
- **5-Layer Prompt Injection Defense**: Hidden-Unicode stripping -> per-turn random-nonce tags (`UNTRUSTED_DATA_<nonce>`) -> heuristic + optional local `gemma-4-e2b-it` classifier -> session taint approval escalation -> outbound URL secret/exfil blocking.

## Environment Promotion (`dev` -> `non-prod` -> `prod`)

| Dimension | `dev` (Dedicated Dev Host / Bosgame) | `non-prod` (Staging) | `prod` |
| --- | --- | --- | --- |
| **Access** | Tailscale (`UI_REQUIRE_AUTH=true`) | Tailscale + Reverse Proxy | Tailscale + Strict Allowlist (`UI_ALLOWED_USERS`) |
| **Secrets** | Unique `.env` secrets (`openssl rand -hex 32`) | Dedicated staging secrets | Dedicated prod secrets + rotated `LLM_PROXY_ENCRYPTION_KEY` |
| **Trust Preset** | `AGENT_WORKSPACE_TRUST_PRESET=balanced` | `balanced` or `strict` | `strict` (`AGENT_REQUIRE_READ_APPROVAL=true`) |
| **KV Prefix Cache** | `AGENT_PRESERVE_KV_PREFIX=true` | `true` | `true` |
| **Compaction Offload** | `AGENT_COMPACTION_MODEL=gemma-4-e2b-it` | `gemma-4-e2b-it` | `gemma-4-e2b-it` |
| **Verification Gate** | Unit + BDD + Red-Team + Live Strata Eval | + Real-DB Integration + Playwright E2E | + Pre-deploy DB backup + `/readyz` check |

## Backup, Restore & Disaster Recovery (RPO / RTO)

- **Target RPO:** Daily automated `pg_dump` (or on-demand before any schema upgrade).
- **Target RTO:** `< 5 minutes` via container recreate + `db_backup_restore.sh restore`.

```bash
# Backup PostgreSQL before upgrading or migrating hosts
./scripts/db_backup_restore.sh backup backups/llm_proxy_$(date +%Y%m%d_%H%M%S).sql.gz

# Restore PostgreSQL onto a new dev/non-prod/prod host
./scripts/db_backup_restore.sh restore backups/llm_proxy_20261218.sql.gz
```

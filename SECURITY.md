# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in `llm-proxy`, please **do not** open a public issue with exploit details. Report it privately to the repository maintainers (for example via GitHub Private Vulnerability Reporting) with steps to reproduce, affected versions, and impact.

## Supported Versions

Only the latest release on the default branch receives security fixes.

## Security Model & Hardening Checklist

- **API & Proxy Authentication (`/api/*`, `/v1/*`):** Requires a non-empty `LLM_PROXY_API_KEY` checked in constant time. Leaving `LLM_PROXY_API_KEY` empty disables those endpoints.
- **Dashboard Authentication (`/ui/*`):** `UI_REQUIRE_AUTH` defaults to `true` in `docker-compose.yml`, accepting Bearer `LLM_PROXY_API_KEY` or `X-Auth-Request-User`/`X-Auth-Request-Email` strictly from `UI_TRUSTED_PROXIES` CIDRs (plus Fetch Metadata / Origin / header CSRF guards).
- **Upstream Credentials at Rest:** Instance API keys stored in PostgreSQL are encrypted with `Fernet` using a key derived via HKDF-SHA256 from `LLM_PROXY_ENCRYPTION_KEY` (always set a distinct 32+ byte secret shared by `server` and `worker`).
- **Placeholder Rejection:** `Settings` rejects `change-me*` placeholder values for `LLM_PROXY_API_KEY` and `LLM_PROXY_ENCRYPTION_KEY`, and Compose requires explicit `POSTGRES_PASSWORD` and `DATABASE_URL` in `.env`.
- **Generate Strong Secrets:**
  ```bash
  openssl rand -base64 32
  ```
- **Secret Rotation:**
  - Rotating `LLM_PROXY_API_KEY` or `POSTGRES_PASSWORD` only requires updating `.env` (and Postgres password) and restarting services.
  - Rotating `LLM_PROXY_ENCRYPTION_KEY` requires re-saving (or migrating) encrypted upstream instance API keys stored in `llm_instances`.
- **TLS & HSTS:** Put `llm-proxy` behind a TLS-terminating reverse proxy when accessed across untrusted networks and set `Strict-Transport-Security: max-age=31536000; includeSubDomains`.
- **SSH Forced-Command Restriction:** Restrict the Wake/Shutdown SSH key on GPU nodes using [ssh_poweroff_gate.sh](scripts/ssh_poweroff_gate.sh) in `authorized_keys`:
  ```text
  restrict,command="/usr/local/bin/ssh_poweroff_gate.sh" ssh-ed25519 AAAA... llm-proxy
  ```
- **Dependency & Secret Scanning:** Before pushing changes, run `ruff`, `pytest`, dependency auditing (`pip-audit`), and secret scanning (such as `gitleaks` or `trufflehog`).

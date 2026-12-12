# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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

[0.1.2]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/KimVNguyen/llm_proxy/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/KimVNguyen/llm_proxy/releases/tag/v0.1.0

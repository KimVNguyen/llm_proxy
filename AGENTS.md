# Agent Development Instructions (`AGENTS.md`)

Follow this workflow, engineering discipline, and verification standard for every feature or change in this repository.

---

## 1. Feature Lifecycle (Strict Order)

1. **Explore & understand first:**
   - Inspect the repository layout, package manifests/lockfiles (`pyproject.toml`, `uv.lock`, `package.json`, etc.), existing patterns, and relevant tests before proposing changes.
   - **Do not trust training data for library APIs or syntax:** Always validate code, signatures, and configuration patterns against the **exact dependency versions** defined in the project's package/lock files (via official current docs/examples or inspecting the installed package directly).
   - Never assume file paths, symbol names, APIs, or configs—verify them directly in the codebase.
2. **Develop the plan first:**
   - Define scope, module boundaries, data/API contracts, edge cases, failure modes, and acceptance criteria before writing implementation code.
   - Ask for clarification when requirements are ambiguous or involve breaking schema/API changes.
3. **Write unit tests first:**
   - Author deterministic unit tests covering expected behavior, boundary conditions, and error paths before implementing the feature.
   - Whenever a bug is discovered and fixed, add a regression test covering the exact failure mode before marking the fix complete.
4. **Implement features one by one:**
   - Build one focused vertical slice at a time. Do not bundle unrelated changes or start the next feature until the current one passes all gates.
5. **Run the full verification gate before moving to the next feature:**
   - **Unit tests** (fast, deterministic, isolated from external flakiness)
   - **Integration tests** (real database, queue, and service boundaries)
   - **Smoke tests** (service startup, health endpoints, primary routes)
   - **End-to-end (E2E) tests** (full user and API workflows)
   - **Linters, type checks & formatters**
   - **Security scans** (dependency vulnerability audit + secret/disclosure scan)
6. **Do not alter the test or validation suite:**
   - Never weaken, relax, skip, delete, or mock away existing tests, assertions, or validation checks to make a change pass—unless explicitly instructed by the user. Fix the implementation instead.

---

## 2. Core Engineering & FOSS Principles

- **DRY (Don't Repeat Yourself):** Extract shared helpers, services, templates/macros, and data-driven mappings instead of duplicating logic across routes, workers, UI handlers, or tests.
- **Maintainability & Modularity:** Keep modules, classes, and functions small, cohesive, and single-purpose with shallow nesting, early returns, and explicit typing/protocols at boundaries.
- **Explicit Error, Resource & Observability Handling:**
  - Never swallow exceptions silently. Handle failure paths explicitly, clean up resources with context managers, and set timeouts on all network, subprocess, and lock operations.
  - Bound queues, buffers, pagination, and background tasks.
  - Log structured, actionable context (correlation/request/job IDs, timings, status) without logging secrets or raw user payloads.
- **Schema & API Backward Compatibility:**
  - Keep database schema changes additive and idempotent (`IF NOT EXISTS`, safe defaults) and verify upgrades against real DB state.
  - Preserve existing API contracts, environment variables, and CLI flags unless an intentional breaking change is approved and documented.
- **Inline Docstrings, Architecture Diagrams & Feature Docs:**
  - Always document new and updated modules, classes, and functions inline using docstrings, and comment the non-obvious *why* rather than the *what*.
  - Create or update architecture diagrams (e.g., Mermaid flowcharts/sequence diagrams) and clear feature instructions whenever adding or modifying features.
- **Conventional Commits & Changelog:**
  - Use Conventional Commits (`feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`) with one logical change per commit, and record user-facing changes in `CHANGELOG.md`.
- **Scoped, Reversible Diffs:** Keep refactors local to the task and preserve unrelated code, comments, and docstrings.

---

## 3. Security, Privacy & Accessibility

- **Zero Secrets or Environment Leakage:** Never commit `.env` files, credentials, API keys, private keys, personal usernames, internal hostnames, hardware MACs, or internal audit notes. Use generic placeholders (`192.168.1.x`, `02:00:00:xx:xx:xx`) in fixtures and examples.
- **Safe Client-Facing Errors:** Log full diagnostic context server-side; return generic, scrubbed error messages to clients without internal URLs, IPs, stack traces, or filesystem paths.
- **Boundary Validation & Injection Prevention:**
  - Validate and sanitize all external inputs at system boundaries.
  - Use parameterized SQL queries only—never interpolate values into SQL or shell commands.
  - Enforce authentication, constant-time secret comparison, CSRF protection, strict CSP (`script-src 'self'`, no inline `<script>` or `on*=` handlers), and `referrer-policy: no-referrer`.
- **Supply Chain Hygiene:** Keep lockfiles in sync with dependency manifests and pin container base images by version or digest.
- **Accessibility (UI Changes):** Maintain semantic HTML, a valid heading hierarchy (`<h1>` -> `<h2>`), keyboard navigation, `:focus-visible` rings, ARIA roles/live regions/labels, `44px` touch targets, and `prefers-reduced-motion` support.

---

## 4. Reporting & Definition of Done

Before marking a feature or task complete:
- [ ] Plan approved/clear and implemented one feature at a time.
- [ ] Unit, integration, smoke, and E2E tests pass after the **final** edit.
- [ ] New features and runtime/configuration changes are rebuilt and deployed to the active environment, and service health is verified before completion.
- [ ] Inline docstrings, architecture diagrams, feature instructions, and `CHANGELOG.md` are updated for the change.
- [ ] Full architectural review completed (maintainability, DRY, security, edge cases, usability/accessibility, and test coverage) with all **High** and **Medium** findings remediated.
- [ ] Linters and security/secret scans pass with zero issues.
- [ ] No tests or validation gates were weakened or bypassed.
- [ ] Final summary cites only directly observed file paths, symbols, and command outputs.

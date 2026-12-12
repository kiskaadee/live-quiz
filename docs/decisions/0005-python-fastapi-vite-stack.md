# ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack

- Status: Accepted (Amended 2026-12-12 for Unified Local LMS & Wave 1 EGM Resolution)
- Date: 2026-11-10

## Context
The unified local LMS (`lmsd` + `learningctl` + offline `validate`) requires a reliable Linux service, strict schema validation, a loopback HTTP API, and an offline browser SPA that renders rich markdown, Mermaid diagrams, KaTeX equations, and code editors. We needed an implementation stack that minimizes friction, protects the local browser surface, and enforces server-authoritative timing cleanly.

## Decision
Implement the unified local LMS using:
- **Backend, Daemon & CLI:** Python 3.11+, FastAPI, Pydantic v2, stdlib `sqlite3`, managed via `uv` on Linux (the supported runtime platform).
- **Static Analysis:** Pyright (type checking) and Ruff (linting/formatting).
- **Frontend & TypeScript Tooling:** Single-page application built via the Rust-powered Vite Plus (`vp`), with all third-party libraries (CodeMirror, Mermaid.js, KaTeX) fully bundled into static assets (`dist/`). `lmsd` mounts and serves `dist/` directly on loopback.

### Localhost HTTP Security & Browser Hardening (`F-09`, `CD-01`, `D-5`, `D-7`, `Z-5(d)`)
- **Static Token-Gated Loopback Listener:** `lmsd` runs a static loopback-only HTTP listener (`127.0.0.1` / `::1`) that rejects all unauthenticated requests (`403`/`404`) when no session is active (no dynamic bind/unbind socket lifecycle).
- **Single Active Session Cardinality (`D-5`):** At most **one `ACTIVE` quiz session daemon-wide** is permitted at a time, eliminating cross-tab cookie collisions and matching single-learner monotonic timing.
- **`Host`/`Origin` & Capability Token Lifecycle (`F-09`, `D-5`):** All HTTP endpoints enforce strict `Host` and `Origin` header validation (mitigating DNS rebinding and cross-origin CSRF) and require an unguessable per-session capability token generated at session start. Launch URLs carrying bootstrap tokens MUST use single-use redemption and emit `Referrer-Policy: no-referrer`; session tokens MUST be invalidated immediately on pause or terminal commit. Exact token transport (launch-URL bootstrap to `HttpOnly` cookie vs. header), entropy length, and HTTP error status codes remain deferred to `DEF-03`.
- **SPA XSS & Content Security Policy (`D-7`):** Because the SPA renders LLM-authored Markdown, Mermaid diagrams, and KaTeX inside the same origin holding the session token, `lmsd` MUST serve a strict Content Security Policy (`default-src 'self'`, no `unsafe-inline` scripts, `connect-src 'self'`), sanitize rendered Markdown HTML, and configure Mermaid with `securityLevel: 'strict'`.

### Temporal Architecture & Lazy Server-Authoritative Timing (`D-2`, `Z-5(c)`)
1. **Linux Monotonic Clock & Startup Reconciliation (`D-2`):**
   - Active assessment time is tracked via `time.monotonic_ns()` (`CLOCK_MONOTONIC`) as an integer nanosecond scalar (`accumulated_active_ns`) against an immutable `time_limit_ns` persisted in SQLite at attempt initialization ([ADR-0012](./0012-unified-encrypted-persistence-and-lifecycle.md)). `CLOCK_MONOTONIC` is unaffected by wall-clock jumps and halts during kernel suspend (ACPI S3/sleep), automatically freezing the active budget when a laptop sleeps.
   - While an attempt is `ACTIVE`, `lmsd` commits a bounded periodic timing checkpoint (e.g. alongside autosaves or on a bounded interval while active) so sudden crashes lose at most one checkpoint interval.
   - **Crash / Reboot Startup Reconciliation (`D-2`):** Because `CLOCK_MONOTONIC` resets to 0 on OS reboot and in-memory anchors vanish on `lmsd` crash (`SIGKILL`/OOM/power loss), `lmsd` MUST atomically transition any attempt found in `ACTIVE` state from a prior daemon process or host boot to `PAUSED` at its last committed `accumulated_active_ns` on startup—never subtracting pre-crash or pre-reboot monotonic timestamps.
   - Any optional idle/disconnect session pause-timeout mechanics remain deferred to `DEF-03`.
2. **Lazy Serialized Deadline Admission (`Z-5(c)`):**
   - No autonomous background `asyncio` watchdog is required. Instead, every session read, autosave, submit, or `learningctl status` call evaluates elapsed active time lazily inside the serialized SQLite write transaction (`BEGIN IMMEDIATE`), sampling `CLOCK_MONOTONIC` *after* acquiring the lock:
     - $T_{\text{elapsed}} < T_{\text{limit}} \implies$ read/mutation accepted and checkpointed.
     - $T_{\text{elapsed}} \ge T_{\text{limit}} \implies$ mutation rejected; transaction atomically commits `TIMED_OUT` and invalidates the session token.
3. **Vite Plus Frontend Client Timing Behavior:**
   - **Presentation Only:** The browser treats `lmsd` state as authoritative; countdowns are local display projections from server payloads (triggering a server check when the visual countdown reaches `0`).
   - **Visibility Resync:** When the tab is hidden, local visual ticks pause; upon returning to visibility (`document.visibilityState === 'visible'`) or reconnecting, the SPA immediately fetches current session state to resynchronize without continuous polling.
4. **Threat Model:**
   Timing is **server-authoritative relative to the browser**, guarding against client clock tampering, background tab throttling, and wall-clock skew. Host-level root tampering remains outside this local formative threat model.

## Alternatives Considered
- **Autonomous Background `asyncio` Watchdog (`Z-5(c)` Alternative):** Rejected. Duplicates deadline enforcement already performed inside `BEGIN IMMEDIATE` and adds background task lifecycle complexity solely to mutate a DB row when no caller is observing it.
- **Dynamic On-Demand HTTP Bind/Unbind (`Z-5(d)` Alternative):** Rejected. Adds socket lifecycle complexity for negligible security gain over a static token-gated loopback listener that rejects unauthenticated requests.
- **Go or Node/TypeScript Backend:** Rejected. Introduces cognitive overhead or extra runtime dependencies compared to Python/FastAPI/Pydantic v2.
- **CDN-hosted Frontend Assets:** Rejected. Breaks offline operation.

## Consequences
- **Positive:** Pydantic v2 provides strict schema enforcement; `uv` enables hermetic Python environments; bundled `vp` assets guarantee 100% offline operation; loopback + `F-09` + CSP/sanitization closes CSRF, DNS-rebinding, and XSS vectors; lazy deadline evaluation + startup reconciliation eliminates watchdog complexity and reboot-clock bugs.
- **Negative / Trade-offs:** Requires a frontend `vp` build step during packaging and single-use token-bearing launch URLs when opening a quiz in the browser.

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & Content Integrity](./0011-immutable-assessments-versioning-and-jcs.md)
- [ADR-0012: Unified SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-encrypted-persistence-and-lifecycle.md)

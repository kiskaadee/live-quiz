# ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack

- Status: Accepted (Amended 2026-12-12)
- Date: 2026-11-10

## Context
The unified local LMS (`lmsd` + `learningctl` + offline `validate`) requires a reliable Linux service, strict schema validation, a loopback HTTP API, and an offline browser SPA that renders Markdown, Mermaid diagrams, KaTeX equations, and code editors. We needed an implementation stack that minimizes friction, protects the local browser surface, and enforces server-authoritative timing.

## Decision
Implement the unified local LMS using:
- **Backend, Daemon & CLI:** Python 3.11+, FastAPI, Pydantic v2, stdlib `sqlite3`, managed via `uv` on Linux (the supported runtime platform).
- **Static Analysis:** Pyright (type checking) and Ruff (linting/formatting).
- **Frontend & TypeScript Tooling:** Single-page application built with Vite Plus (`vp`), with all third-party libraries (CodeMirror, Mermaid.js, KaTeX) bundled into static assets (`dist/`). `lmsd` mounts and serves `dist/` directly on loopback.
  - *Implementation note (2026-12-28):* `web/` is currently built with standard Vite 6, React 19, and TypeScript (`npm --prefix web run build` / `vite build`, `tsc --noEmit`) rather than Vite Plus (`vp`), bundling CodeMirror 6, Marked + DOMPurify, KaTeX, and Mermaid (`securityLevel: 'strict'`) into `src/live_quiz/web/dist/`.

### Localhost HTTP Hardening & Browser Security
- **Static Token-Gated Loopback Listener:** `lmsd` runs a static loopback-only HTTP listener (`127.0.0.1` / `::1`) that rejects all unauthenticated requests (`403`/`404`) when no session is active (no dynamic bind/unbind socket lifecycle).
- **Single Active Session Cardinality:** At most **one `ACTIVE` quiz session daemon-wide** is permitted at a time, eliminating cross-tab cookie collisions and matching single-learner monotonic timing.
- **`Host`/`Origin` & Session Capability Token Lifecycle:** All HTTP endpoints enforce strict `Host` and `Origin` header validation (mitigating DNS rebinding and cross-origin CSRF) and require an unguessable **session capability token** generated at session start (and freshly minted whenever a `PAUSED` attempt resumes). Launch URLs carrying bootstrap tokens MUST use single-use redemption and emit `Referrer-Policy: no-referrer`; session tokens MUST be invalidated immediately on pause or terminal commit.
- **Token Mechanics (`DEF-03` — HTTP/Cookie Contract Implemented):** Single-use 256-bit `GET /session/bootstrap?token=...` redemption to an `HttpOnly; SameSite=Strict; Path=/` cookie (`lms_session`), strict `Host`/`Origin`/`Sec-Fetch-Site`/CSP middleware, streaming `413` body cap, and HTTP error status codes (`400`/`403`/`404`/`409`/`413`/`422`/`503`) are implemented in `src/live_quiz/http/app.py` ([PR #16](https://github.com/kiskaadee/live-quiz/pull/16)). Only optional session idle/disconnect pause-timeout mechanics remain deferred under `DEF-03`.
- **SPA XSS & Content Security Policy:** Because the SPA renders LLM-authored Markdown, Mermaid diagrams, and KaTeX inside the same origin holding the session token, `lmsd` MUST serve a strict Content Security Policy (`default-src 'self'`, no `unsafe-inline` scripts, `connect-src 'self'`), sanitize rendered Markdown HTML, and configure Mermaid with `securityLevel: 'strict'`.

### Temporal Architecture & Lazy Server-Authoritative Timing
1. **Linux Monotonic Clock & Startup Reconciliation:**
   - Active assessment time is tracked via `time.monotonic_ns()` (`CLOCK_MONOTONIC`) as an integer nanosecond scalar (`accumulated_active_ns`) against an immutable `time_limit_ns` persisted in SQLite at attempt initialization ([ADR-0012](./0012-unified-sqlite-persistence-and-lifecycle.md)). `CLOCK_MONOTONIC` is unaffected by wall-clock jumps and halts during kernel suspend (ACPI S3/sleep), automatically freezing the active budget when a laptop sleeps.
   - While an attempt is `ACTIVE`, `lmsd` commits a bounded periodic timing checkpoint (e.g. alongside autosaves or on a bounded interval while active) so sudden crashes lose at most one checkpoint interval.
   - **Crash / Reboot Startup Reconciliation:** Because `CLOCK_MONOTONIC` resets to 0 on OS reboot and in-memory anchors vanish on `lmsd` crash (`SIGKILL`/OOM/power loss), `lmsd` MUST atomically transition any attempt found in `ACTIVE` state from a prior daemon process or host boot to `PAUSED` at its last committed `accumulated_active_ns` on startup—never subtracting pre-crash or pre-reboot monotonic timestamps.
   - Any optional idle/disconnect session pause-timeout mechanics remain deferred to `DEF-03`.
2. **Lazy Serialized Deadline Admission:**
   - No autonomous background `asyncio` watchdog is required. Instead, every session read, autosave, submit, or `learningctl status` call evaluates elapsed active time lazily inside the serialized SQLite write transaction (`BEGIN IMMEDIATE`), sampling `CLOCK_MONOTONIC` *after* acquiring the lock:
     - `elapsed_active_ns < time_limit_ns` → read/mutation accepted and checkpointed.
     - `elapsed_active_ns >= time_limit_ns` → mutation rejected; transaction atomically commits `TIMED_OUT` and invalidates the session token.
3. **Vite Plus Frontend Client Timing Behavior:**
   - **Presentation Only:** The browser treats `lmsd` state as authoritative; countdowns are local display projections from server payloads (triggering a server check when the visual countdown reaches `0`).
   - **Visibility Resync:** When the tab is hidden, local visual ticks pause; upon returning to visibility (`document.visibilityState === 'visible'`) or reconnecting, the SPA immediately fetches current session state to resynchronize without continuous polling.
4. **Threat Model:**
   Timing is **server-authoritative relative to the browser**, guarding against client clock tampering, background tab throttling, and wall-clock skew. Host-level root tampering remains outside this local formative threat model.

## Alternatives Considered
- **Autonomous Background `asyncio` Watchdog:** Rejected. Duplicates deadline enforcement already performed inside `BEGIN IMMEDIATE` and adds background task lifecycle complexity solely to mutate a DB row when no caller is observing it.
- **Dynamic On-Demand HTTP Bind/Unbind:** Rejected. Adds socket lifecycle complexity for negligible security gain over a static token-gated loopback listener that rejects unauthenticated requests.
- **Go or Node/TypeScript Backend:** Rejected. Introduces cognitive overhead or extra runtime dependencies compared to Python/FastAPI/Pydantic v2.
- **CDN-hosted Frontend Assets:** Rejected. Breaks offline operation.

## Consequences
- **Positive:** Pydantic v2 provides strict schema enforcement; `uv` enables hermetic Python environments; bundled `vp` assets enable offline operation without network dependencies; loopback hardening + CSP/sanitization closes CSRF, DNS-rebinding, and XSS vectors; lazy deadline evaluation + startup reconciliation eliminates watchdog complexity and reboot-clock bugs.
- **Negative / Trade-offs:** Requires a frontend `vp` build step during packaging and single-use token-bearing launch URLs when opening a quiz in the browser.

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & Content Integrity](./0011-immutable-assessments-and-relational-integrity.md)
- [ADR-0012: Unified SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-sqlite-persistence-and-lifecycle.md)

# ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack

- Status: Accepted (Amended 2026-12-11 for Unified Local LMS — `CD-01`, `CD-03`, `F-09`)
- Date: 2026-11-10

## Context
The unified local LMS (`lmsd` + `learningctl` + offline `validate`) requires a reliable Linux service, strict JSON/schema validation, a session-scoped loopback HTTP API, and an offline browser SPA that renders rich markdown, Mermaid diagrams, KaTeX equations, and code editors. We needed an implementation stack that minimizes friction, maximizes maintainability, and aligns with the author's Linux/NixOS workflow.

## Decision
Implement the unified local LMS using:
- **Backend, Daemon & CLI:** Python 3.11+, FastAPI, Pydantic v2, managed via `uv` on Linux (the supported runtime platform).
- **Static Analysis:** Pyright (type checking) and Ruff (linting/formatting).
- **Frontend & TypeScript Tooling:** Single-page application built via the Rust-powered Vite Plus (`vp`), with all third-party libraries (CodeMirror, Mermaid.js, KaTeX) fully bundled into static assets (`dist/`). `lmsd` mounts and serves `dist/` directly on loopback for active quiz sessions.

### Localhost HTTP Security (`F-09`, `CD-01`)
- The quiz HTTP surface binds strictly to loopback (`127.0.0.1` / `::1`) and is enabled or authorized only for active sessions (exact listener lifecycle—on-demand bind vs. token-gated listener—deferred to `DEF-05`).
- All HTTP endpoints enforce strict `Host` and `Origin` header validation (mitigating DNS rebinding and cross-origin CSRF) and require an unguessable per-session capability token generated at session start for session access and all state-mutating API calls.
- Exact token transport (launch-URL bootstrap to `HttpOnly` cookie vs. custom header), entropy length, and HTTP error status codes remain deferred to `DEF-03`.

### Strict Validation Boundary (`B2.1`, `B2.2`)
- At questionnaire ingestion and offline `validate` boundaries, Layer 1 strict JSON parsing (`B2.2` profile) runs prior to Pydantic v2 structural validation (`extra="forbid"`, `strict=True`).
- The original parsed JSON tree—never Pydantic's `model_dump()`—serves as input to Layer 2 RFC 8785 JCS canonicalization ([ADR-0011](./0011-immutable-assessments-versioning-and-jcs.md)).

### Temporal Architecture & Server-Authoritative Timing
1. **Linux Monotonic Clocks:**
   - Active assessment time is tracked via `time.monotonic_ns()` (`CLOCK_MONOTONIC`) as an integer nanosecond scalar (`accumulated_active_ns`) against an immutable `time_limit_ns` persisted in the unified database at attempt initialization ([ADR-0012](./0012-unified-encrypted-persistence-and-lifecycle.md)). `CLOCK_MONOTONIC` is unaffected by wall-clock jumps and halts during kernel suspend (ACPI S3/sleep), freezing the active budget when a laptop sleeps.
   - Any operational idle/pause session-expiry timeout mechanics (including `CLOCK_BOOTTIME` / `/proc/sys/kernel/random/boot_id` handling) remain deferred to `DEF-03`.
2. **Autonomous Watchdog & Serialized Deadline Admission:**
   - An `asyncio` watchdog monitors remaining active budget and transitions an active attempt to `TIMED_OUT` when elapsed active time reaches `time_limit_ns` without waiting for client interaction.
   - Every response mutation endpoint (autosave, submit) independently verifies the deadline inside the serialized SQLite write transaction (`BEGIN IMMEDIATE`), sampling monotonic time *after* acquiring the write lock:
     - $T_{\text{elapsed}} < T_{\text{limit}} \implies$ mutation accepted and committed.
     - $T_{\text{elapsed}} \ge T_{\text{limit}} \implies$ mutation rejected; endpoint atomically commits `TIMED_OUT`.
   - A delayed watchdog can never admit late submissions.
3. **Vite Plus Frontend Client Timing Behavior:**
   - **Presentation Only:** The browser treats `lmsd` state as authoritative; countdowns are local display projections from server payloads.
   - **Visibility Resync:** When the tab is hidden, local visual ticks pause; upon returning to visibility (`document.visibilityState === 'visible'`) or reconnecting, the SPA immediately fetches current session state to resynchronize without continuous polling.
4. **Threat Model:**
   Timing is **server-authoritative relative to the browser**, guarding against client clock tampering, background tab throttling, and wall-clock skew. Host-level root tampering remains outside this local formative threat model.

## Alternatives Considered
- **Go Backend:** Rejected. Introduces cognitive overhead and unfamiliar web/routing paradigms for the primary maintainer.
- **Node/TypeScript Backend:** Rejected. Adds an unnecessary server-side runtime dependency alongside Python tooling.
- **Standard npm/Vite without Rust Tooling:** Rejected. Vite Plus (`vp`) provides unified, high-performance bundling and tooling.
- **CDN-hosted Frontend Assets:** Rejected. Breaks offline operation.

## Consequences
- **Positive:** Pydantic v2 provides strict schema enforcement; `uv` enables hermetic Python environments; bundled `vp` assets guarantee 100% offline operation; loopback + `F-09` gating closes cross-tab CSRF and DNS-rebinding vectors.
- **Negative / Trade-offs:** Requires a frontend `vp` build step during packaging and token-bearing session URLs when opening a quiz in the browser.

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & RFC 8785 JCS Integrity](./0011-immutable-assessments-versioning-and-jcs.md)
- [ADR-0012: Unified Encrypted SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-encrypted-persistence-and-lifecycle.md)

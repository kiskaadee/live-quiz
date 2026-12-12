# ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation

- Status: Accepted (Supersedes [ADR-0001](./0001-standalone-web-application.md) and [ADR-0002](./0002-harness-agnostic-process-lifecycle.md); Revised 2026-12-12 for Wave 1 EGM Resolution)
- Date: 2026-12-11

## Context
Earlier architecture designs separated the quiz runtime (`live-quiz` foreground HTTP process) from the persistent Learning Registry (`learning-registryd` daemon + `learningctl` CLI). That split required cross-process integration plumbing: temporary `questionnaire.json` materialization, `SESSION_READY` stdout NDJSON handshakes, cross-process `flock` status probing, standalone `--output <path>` conflict contracts, and multi-user filesystem staging. On a single-learner local Linux host, those cross-process mechanics added substantial complexity without proportional security benefit. We needed a unified local LMS architecture that collapses runtime and registry into one cohesive service while preserving our agent-facing trust boundary, browser-facing blind-pass isolation, workspace provenance, and authoring ergonomics.

## Decision
Collapse the assessment engine and Learning Registry into a **single unified local LMS** (`lmsd` daemon + `learningctl` CLI + bundled SPA + offline `validate`) governed by the following invariants (`CD-01`, `CD-02`, `F-09`, `BL-06`, `S1-10`, `S1-14`, `D-4`, `D-5`, `D-7`, `Z-3`, `Z-5`):

1. **Single Unified Daemon (`lmsd`) & OS Service Boundary (`CD-01`, `BL-06`, `D-7`, `Z-3`):**
   - One OS-wide daemon (`lmsd`) runs under a dedicated OS service account (e.g. `learning-registry` / `lms`, managed via systemd socket activation `Accept=no` with serialized writes) and exclusively owns the unified stdlib `sqlite3` database protected by `0600` service-user file permissions ([ADR-0012](./0012-unified-encrypted-persistence-and-lifecycle.md)).
   - **Socket Activation Liveness (`D-7`):** `lmsd` MUST NOT idle-exit while any quiz attempt is `ACTIVE`.
   - Agent skills and user shells never access the SQLite database file directly; they interact with `lmsd` strictly through the narrow black-box `learningctl` CLI over private typed UDS IPC.
   - **Server-Side UDS Rubric State Gate (`D-4`):** Rubric retrieval via `learningctl` MUST be scoped to a specific terminal `attempt_id` and MUST fail closed if any `ACTIVE` or `PAUSED` attempt exists for that `assessment_id` ([ADR-0004](./0004-questionnaire-rubric-separation.md)).
2. **Static Token-Gated Loopback HTTP & `F-09` Security (`CD-01`, `F-09`, `D-5`, `D-7`, `Z-5(d)`, `ADR-0005`):**
   - `lmsd` runs a static loopback-only HTTP listener (`127.0.0.1` / `::1`) that rejects all unauthenticated requests (`403`/`404`) when no session is active (no dynamic bind/unbind socket lifecycle).
   - **Single Active Session (`D-5`):** At most one `ACTIVE` quiz session daemon-wide is permitted at a time.
   - All HTTP routes enforce strict `Host` and `Origin` header validation (mitigating DNS rebinding and cross-origin CSRF), serve a strict CSP with sanitized Markdown and Mermaid `securityLevel: 'strict'` (`D-7`), require an unguessable per-session capability token (single-use bootstrap redemption + `Referrer-Policy: no-referrer`, invalidated immediately on pause or terminal commit), and enforce strict route/DTO blind-pass isolation ([ADR-0004](./0004-questionnaire-rubric-separation.md)).
3. **Registry-Only Execution + Single-Mode Offline `validate` (`CD-02`, `Z-1`):**
   - Standalone quiz execution (`--questionnaire <path> --output <path>`) is eliminated. Every executed quiz runs through `lmsd` against a registered `AVAILABLE` assessment in a registered workspace.
   - A purely offline `validate` command (running Pydantic `strict=True` + `extra="forbid"` structural validation on `questionnaire.json` and `rubric.json` without touching `lmsd` or the DB) is retained for `quiz-designer` authoring and CI testing. Because registration is now a single atomic transaction (`Z-1`), offline `validate` no longer needs separate "draft vs. registered-pair" `assessment_id` modes.
   - Any future JSON export of an attempt or evaluation is a read-only query from `lmsd` (`DEF-04`), not an execution handoff mechanism.
4. **Workspace Provenance & Fail-Closed DB Taxonomy (`BL-06`, `S1-10`, `D-7`, `Z-5(d)`):**
   - Workspaces are logical provenance resolved via the nearest-ancestor `.learning-workspace` marker (`workspace_id`); Git repository roots are explicitly rejected as workspace boundaries.
   - Host provisioning is strictly separate from `learningctl init`; `init` registers a workspace and never silently recreates a missing global DB.
   - Same-directory `learningctl init` is idempotent when `.learning-workspace` already exists and its `workspace_id` is validly registered in the global DB; unknown or malformed markers fail closed (`UNREGISTERED_WORKSPACE_MARKER`) without overwriting or bypassing to a parent marker.
   - `learningctl status --all` MUST succeed even when invoked outside a `.learning-workspace` directory (`D-7`).
   - Daemon and DB failures fail closed into five deterministic categories: `NOT_PROVISIONED`, `MISSING_OR_LOCKED`, `CORRUPT`, `MIGRATION_REQUIRED`, and `UNSUPPORTED_SCHEMA`.
   - Schema mismatches fail closed with `MIGRATION_REQUIRED` and require an explicit admin migration command gated on a pre-migration verified SQLite backup ([ADR-0012](./0012-unified-encrypted-persistence-and-lifecycle.md)).
5. **CLI Versioning & Strict Agent/Admin Privilege Cutoff (`S1-14`, `Z-5(a)`):**
   - `learningctl --json` emits a single global CLI JSON format version (replacing speculative per-command `<major>.<minor>` tracking until breaking CLI divergence is needed).
   - Privileged host provisioning, DB schema migration, and backup restore are strictly excluded from agent-facing `learningctl` and confined to admin tooling.

### Deferred Implementation Boundaries (Explicitly Unresolved)
- **`DEF-03`:** Exact `F-09` capability-token transport (launch-URL bootstrap to `HttpOnly` cookie vs. custom header), token entropy, HTTP error status codes, optional idle/disconnect pause-timeout mechanics, and offline `validate` CLI flags/output schema.
- **`DEF-04`:** Exact `.learning-workspace` optional metadata fields, `learningctl` subcommand/flag spellings, JSON error/response schemas, opt-in `ABANDONED` listing flag, optional read-only JSON export, and `learningctl.md`.
- **`DEF-05`:** Exact systemd `.socket`/`.service`/`.timer` directives, UDS path/group/modes, private IPC wire framing, XDG runtime/state paths, admin migrate/restore tooling, and backup retention/external sync target.

## Alternatives Considered
- **Separate Unprivileged HTTP Worker Spawned per Quiz (`CD-01` Alternative):** Rejected. Reintroduces subprocess lifecycle management, readiness handshakes, crash/orphan reconciliation, and cross-process state sync for minimal additional benefit under a single-learner local formative threat model.
- **Dynamic On-Demand HTTP Listener Bind/Unbind (`Z-5(d)` Alternative):** Rejected. Adds socket lifecycle complexity for negligible security gain over a static token-gated loopback listener.
- **Retaining a Lightweight Stateless Standalone CLI Mode (`CD-02` Alternative):** Rejected. Preserves a second HTTP bootstrap path, `--output <path>` file-conflict semantics, and dual-mode schema branching.
- **Silent Auto-Migration on Daemon Startup (`S1-10` Alternative):** Rejected. Blurs socket-activated availability with disruptive schema mutations and risks unverified upgrades.

## Consequences
- **Positive:** Eliminates all cross-process quiz orchestration plumbing; keeps agent shells strictly isolated from the SQLite DB (`0600` service user) and admin operations; closes localhost CSRF/DNS-rebinding/XSS vectors (`F-09`, `D-7`); prevents mid-quiz rubric fetches over UDS (`D-4`).
- **Negative / Trade-offs:** Quiz HTTP handlers share OS process memory with `lmsd` (mitigated by strict route/DTO isolation under our formative single-learner threat model); unregistered questionnaires cannot be taken in the browser without registering them in a workspace first.

## Related Decisions
- [ADR-0001: Standalone Local Web Application](./0001-standalone-web-application.md) *(Superseded)*
- [ADR-0002: Harness-Agnostic Process Lifecycle](./0002-harness-agnostic-process-lifecycle.md) *(Superseded)*
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack](./0005-python-fastapi-vite-stack.md)
- [ADR-0008: Two-Product Repository Architecture](./0008-two-product-repository-architecture.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & Content Integrity](./0011-immutable-assessments-versioning-and-jcs.md)
- [ADR-0012: Unified SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-encrypted-persistence-and-lifecycle.md)

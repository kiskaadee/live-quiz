# ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation

- Status: Accepted (Supersedes [ADR-0001](./0001-standalone-web-application.md) and [ADR-0002](./0002-harness-agnostic-process-lifecycle.md); Revised 2026-12-12)
- Date: 2026-12-11

## Context
Earlier architecture designs separated the quiz runtime (`live-quiz` foreground HTTP process) from the persistent learning registry (`learning-registryd` daemon + `learningctl` CLI). That split required cross-process integration plumbing: temporary `questionnaire.json` materialization, stdout readiness handshakes, cross-process `flock` status probing, standalone `--output <path>` conflict contracts, and intermediate filesystem staging. On a single-learner local Linux host, those cross-process mechanics added substantial complexity without proportional security benefit. We needed a unified local LMS architecture that collapses runtime and registry into one cohesive service while preserving our agent-facing trust boundary, browser-facing blind-pass isolation, workspace provenance, and authoring ergonomics.

## Decision
Collapse the assessment engine and learning registry into a **single unified local LMS** (`lmsd` daemon + `learningctl` CLI + bundled SPA + offline `validate`) governed by the following invariants:

1. **Single Unified Daemon (`lmsd`) & OS Service Boundary:**
   - One OS-wide daemon (`lmsd`) runs under a dedicated OS service account (e.g. `learning-registry` / `lms`, managed via systemd socket activation `Accept=no` with serialized writes) and exclusively owns the unified stdlib `sqlite3` database protected by `0600` service-user file permissions ([ADR-0012](./0012-unified-sqlite-persistence-and-lifecycle.md)).
   - **Socket Activation Liveness:** `lmsd` MUST NOT idle-exit while any quiz attempt is `ACTIVE`.
   - Agent skills and user shells never access the SQLite database file directly; they interact with `lmsd` strictly through the narrow black-box `learningctl` CLI over private typed UDS IPC.
   - **Server-Side UDS Rubric State Gate:** Rubric retrieval via `learningctl` MUST be scoped to a specific terminal `attempt_id` and MUST fail closed if any `ACTIVE` or `PAUSED` attempt exists for that `assessment_id` ([ADR-0004](./0004-questionnaire-rubric-separation.md)).
2. **Static Token-Gated Loopback HTTP & Localhost Hardening ([ADR-0005](./0005-python-fastapi-vite-stack.md)):**
   - `lmsd` runs a static loopback-only HTTP listener (`127.0.0.1` / `::1`) that rejects all unauthenticated requests (`403`/`404`) when no session is active (no dynamic bind/unbind socket lifecycle).
   - **Single Active Session:** At most one `ACTIVE` quiz session daemon-wide is permitted at a time.
   - **Origin & Token Hardening:** All HTTP routes enforce strict `Host` and `Origin` header validation (mitigating DNS rebinding and cross-origin CSRF) and require an unguessable **session capability token** (single-use bootstrap redemption, `Referrer-Policy: no-referrer`, invalidated immediately on pause or terminal commit).
   - **Browser & DTO Isolation:** HTTP responses serve a strict CSP with sanitized Markdown and Mermaid `securityLevel: 'strict'`, and quiz handlers enforce route/DTO blind-pass isolation ([ADR-0004](./0004-questionnaire-rubric-separation.md)).
3. **Registry-Only Execution + Single-Mode Offline `validate`:**
   - Standalone quiz execution (`--questionnaire <path> --output <path>`) is eliminated. Every executed quiz runs through `lmsd` against a registered `AVAILABLE` assessment in a registered workspace.
   - An offline `validate` command (running Pydantic `strict=True` + `extra="forbid"` structural validation on `questionnaire.json` and `rubric.json` without touching `lmsd` or the DB) is retained for `quiz-designer` authoring and CI testing. Because registration is a single atomic transaction ([ADR-0011](./0011-immutable-assessments-and-relational-integrity.md)), offline `validate` uses one uniform validation mode.
   - Any future JSON export of an attempt or evaluation is a read-only query from `lmsd` (`DEF-04`), not an execution handoff mechanism.
4. **Workspace Provenance, Host Provisioning & Fail-Closed DB Taxonomy:**
   - Workspaces are resolved strictly via the nearest-ancestor `.learning-workspace` marker file (`workspace_id`); `.git` directories are never used as an implicit workspace fallback.
   - One-time **host provisioning** (creating the dedicated OS service user, initializing the `0600` SQLite DB, and installing systemd/UDS access; exact unit specs in `DEF-05`) is separate from `learningctl init`; `init` registers a workspace and never silently recreates a missing global DB.
   - Same-directory `learningctl init` is idempotent when `.learning-workspace` already exists and its `workspace_id` is validly registered at that same `root_path` in the global DB; unknown, malformed, or copied markers referencing a `workspace_id` registered at a different `root_path` fail closed (`UNREGISTERED_WORKSPACE_MARKER`) without overwriting or bypassing to a parent marker (returning structured recovery `details` from `src/live_quiz/services/core.py`).
   - `learningctl status --all` MUST succeed even when invoked outside a `.learning-workspace` directory.
   - Daemon and DB failures fail closed into five deterministic categories: `NOT_PROVISIONED`, `MISSING_OR_LOCKED`, `CORRUPT`, `MIGRATION_REQUIRED`, and `UNSUPPORTED_SCHEMA`.
   - Schema mismatches fail closed with `MIGRATION_REQUIRED` and require an explicit admin migration command gated on a pre-migration verified SQLite backup ([ADR-0012](./0012-unified-sqlite-persistence-and-lifecycle.md)).
5. **CLI Versioning & Strict Agent/Admin Privilege Cutoff:**
   - `learningctl --json` emits a single global CLI JSON format version.
   - Privileged host provisioning, DB schema migration, and backup restore are excluded from agent-facing `learningctl` and confined to the out-of-band `lmsd-admin` operator CLI (`src/live_quiz/admin_cli.py`).

### Deferred Implementation Boundaries (Explicitly Unresolved)
- **`DEF-03` *(HTTP/Cookie Contract Implemented; Idle Timeout Deferred)*:** Single-use 256-bit `GET /session/bootstrap?token=...` redemption to `HttpOnly; SameSite=Strict; Path=/` cookie (`lms_session`), strict `Host`/`Origin`/`Sec-Fetch-Site`/CSP middleware, streaming `413` body cap, and HTTP error status codes (`400`/`403`/`404`/`409`/`413`/`422`/`503`) are implemented in `src/live_quiz/http/app.py`. Optional idle/disconnect pause-timeout mechanics remain deferred.
- **`DEF-04` *(Implemented)*:** `.learning-workspace` metadata, `learningctl` subcommand/flag grammar, JSON error/response schemas (`schemas/cli/`), runtime CLI commands, and [`docs/learningctl.md`](../learningctl.md) are implemented on `main`.
- **`DEF-05` *(Implemented; Optional Automated Off-Host Sync Deferred)*:** Private UDS IPC wire framing (`ipc_version: 1`, 4-byte big-endian length prefix, 16 MiB cap in `src/live_quiz/ipc/protocol.py`), out-of-band `lmsd-admin` (`provision`/`health`/`migrate`/`backup`/`restore`), systemd `LISTEN_FDS=1` socket activation, active-session-guarded `--idle-timeout-s`, `packaging/systemd/*.{socket,service,timer}` (`User=lmsd`, `SocketGroup=live-quiz`, `0660` `/run/live-quiz/lmsd.sock`, `/var/lib/live-quiz/lms.sqlite3`, `--http-port 8765`, `--idle-timeout-s 300`, daily `--keep 14`), `tests/test_packaging_wheel.py`, and `packaging/README.md` are implemented on `main` ([PR #21](https://github.com/kiskaadee/live-quiz/pull/21), [PR #22](https://github.com/kiskaadee/live-quiz/pull/22), [PR #23](https://github.com/kiskaadee/live-quiz/pull/23)). Only optional automated off-host encrypted backup sync wiring (`age`/`restic` manual recipes are documented in `packaging/README.md`) remains deferred.

## Alternatives Considered
- **Separate Unprivileged HTTP Worker Spawned per Quiz:** Rejected. Reintroduces subprocess lifecycle management, readiness handshakes, crash/orphan reconciliation, and cross-process state sync for minimal additional benefit under a single-learner local formative threat model.
- **Dynamic On-Demand HTTP Listener Bind/Unbind:** Rejected. Adds socket lifecycle complexity for negligible security gain over a static token-gated loopback listener.
- **Retaining a Lightweight Stateless Standalone CLI Mode:** Rejected. Preserves a second HTTP bootstrap path, `--output <path>` file-conflict semantics, and dual-mode schema branching.
- **Silent Auto-Migration on Daemon Startup:** Rejected. Blurs socket-activated availability with disruptive schema mutations and risks unverified upgrades.

## Consequences
- **Positive:** Eliminates all cross-process quiz orchestration plumbing; keeps agent shells strictly isolated from the SQLite DB (`0600` service user) and admin operations; closes localhost CSRF/DNS-rebinding/XSS vectors; prevents mid-quiz rubric fetches over UDS.
- **Negative / Trade-offs:** Quiz HTTP handlers share OS process memory with `lmsd` (mitigated by strict route/DTO isolation under our formative single-learner threat model); unregistered questionnaires cannot be taken in the browser without registering them in a workspace first.

## Related Decisions
- [ADR-0001: Standalone Local Web Application](./0001-standalone-web-application.md) *(Superseded)*
- [ADR-0002: Harness-Agnostic Process Lifecycle](./0002-harness-agnostic-process-lifecycle.md) *(Superseded)*
- [ADR-0003: Static Code Challenges Without Runtime Execution](./0003-static-code-challenges.md)
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack](./0005-python-fastapi-vite-stack.md)
- [ADR-0008: Two-Product Repository Architecture](./0008-two-product-repository-architecture.md)
- [ADR-0009: Modular, Portable Reference Skills Collection](./0009-modular-portable-reference-skills.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & Content Integrity](./0011-immutable-assessments-and-relational-integrity.md)
- [ADR-0012: Unified SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-sqlite-persistence-and-lifecycle.md)

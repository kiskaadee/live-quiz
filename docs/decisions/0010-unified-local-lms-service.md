# ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation

- Status: Accepted (Supersedes [ADR-0001](./0001-standalone-web-application.md) and [ADR-0002](./0002-harness-agnostic-process-lifecycle.md))
- Date: 2026-12-11

## Context
Earlier architecture designs separated the quiz runtime (`live-quiz` foreground HTTP process) from the persistent encrypted Learning Registry (`learning-registryd` daemon + `learningctl` CLI). That split required cross-process integration plumbing: temporary `questionnaire.json` materialization, `SESSION_READY` stdout NDJSON handshakes, cross-process `flock` status probing, standalone `--output <path>` conflict contracts, and multi-user filesystem staging. On a single-learner local Linux host, those cross-process mechanics added substantial complexity without proportional security benefit. We needed a unified local LMS architecture that collapses runtime and registry into one cohesive service while preserving our agent-facing trust boundary, browser-facing blind-pass isolation, workspace provenance, and authoring ergonomics.

## Decision
Collapse the assessment engine and Learning Registry into a **single unified local LMS** (`lmsd` daemon + `learningctl` CLI + bundled SPA + offline `validate`) governed by the following invariants (`CD-01`, `CD-02`, `F-09`, `BL-06`, `S1-10`, `S1-14`):

1. **Single Unified Daemon (`lmsd`) & OS Service Boundary (`CD-01`, `BL-06`):**
   - One OS-wide daemon (`lmsd`) runs under a dedicated OS service account (e.g. `learning-registry` / `lms`, managed via systemd socket activation `Accept=no` with serialized writes) and exclusively owns the unified encrypted SQLite database ([ADR-0012](./0012-unified-encrypted-persistence-and-lifecycle.md)).
   - Agent skills and user shells never access the encrypted database file or key material directly; they interact with `lmsd` strictly through the narrow black-box `learningctl` CLI over private typed UDS IPC.
2. **Session-Scoped Loopback HTTP & `F-09` Security (`CD-01`, `F-09`, `ADR-0004`, `ADR-0005`):**
   - `lmsd` serves the bundled quiz SPA strictly on loopback (`127.0.0.1` / `::1`) and enables or authorizes the quiz HTTP surface only for active quiz sessions.
   - All HTTP routes enforce strict `Host` and `Origin` header validation (mitigating DNS rebinding and cross-origin CSRF) and require an unguessable per-session capability token generated at session start for session access and all state-mutating API calls.
   - Quiz HTTP handlers enforce strict route/DTO isolation: they serialize only the active session's public questionnaire DTOs and accept learner response mutations, with zero access to `rubric.json`, grading logic, DB credentials, or unrelated workspaces/assessments.
3. **Registry-Only Execution + Offline `validate` (`CD-02`):**
   - Standalone quiz execution (`--questionnaire <path> --output <path>`) is eliminated. Every executed quiz runs through `lmsd` against a registered `AVAILABLE` assessment in a registered workspace.
   - A purely offline `validate` command (running Layer 1 `B2.2` strict JSON parsing, structural schema validation, and RFC 8785 JCS $H_q$ calculation without touching `lmsd` or the DB) is retained for `quiz-designer` authoring and CI conformance testing.
   - Offline `validate` must support validating a pre-registration draft `questionnaire.json` (before `REGISTERING` allocates `assessment_id`) while clearly distinguishing **draft validation** from **registered-pair validation** (`assessment_id` present and final $H_q$ bound to `rubric.json`).
   - Any future JSON export of an attempt or evaluation is a read-only query from `lmsd` (`DEF-04`), not an execution handoff mechanism.
4. **Workspace Provenance & Fail-Closed DB Taxonomy (`BL-06`, `S1-10`):**
   - Workspaces are logical provenance resolved via the nearest-ancestor `.learning-workspace` marker (`workspace_id`); Git repository roots are explicitly rejected as workspace boundaries.
   - Host provisioning is strictly separate from `learningctl init`; `init` registers a workspace and never silently recreates a missing global DB.
   - Same-directory `learningctl init` is idempotent when `.learning-workspace` already exists and its `workspace_id` is validly registered in the global DB; unknown or malformed markers fail closed (`UNREGISTERED_WORKSPACE_MARKER`) without overwriting or bypassing to a parent marker.
   - Daemon and DB failures fail closed into five deterministic categories: `NOT_PROVISIONED`, `MISSING_OR_LOCKED`, `CORRUPT`, `MIGRATION_REQUIRED`, and `UNSUPPORTED_SCHEMA`.
   - Schema mismatches fail closed with `MIGRATION_REQUIRED` and require an explicit out-of-band admin migration command gated on a freshly verified encrypted backup ([ADR-0012](./0012-unified-encrypted-persistence-and-lifecycle.md)).
5. **CLI Versioning & Strict Agent/Admin Privilege Cutoff (`S1-14`):**
   - Every `learningctl --json` command emits a per-command `schema_version` string formatted as `"<major>.<minor>"` (e.g. `"1.0"`, `"1.1"`, `"2.0"`). Additive changes increment `minor`; breaking changes increment `major`; callers ignore unknown fields and reject unsupported major versions. This CLI output `schema_version` is completely independent of `questionnaire.json`'s `schema_version` ([ADR-0011](./0011-immutable-assessments-versioning-and-jcs.md)).
   - Privileged host provisioning, encryption key escrow/import, DB schema migration, and backup restore are strictly excluded from agent-facing `learningctl` and confined to out-of-band admin tooling.

### Deferred Implementation Boundaries (Explicitly Unresolved)
- **`DEF-03`:** Exact `F-09` capability-token transport (launch-URL bootstrap to `HttpOnly` cookie vs. custom header), token entropy, HTTP error status codes, and offline `validate` CLI flags/output schema.
- **`DEF-04`:** Exact `.learning-workspace` optional metadata fields, `learningctl` subcommand/flag spellings, JSON error/response schemas, optional read-only JSON export, and `learningctl.md`.
- **`DEF-05`:** Exact systemd `.socket`/`.service` directives, session-scoped HTTP listener lifecycle (on-demand bind vs. token-gated listener), UDS path/group/modes, private IPC wire framing, and XDG runtime/state paths.

## Alternatives Considered
- **Separate Unprivileged HTTP Worker Spawned per Quiz (`CD-01` Alternative):** Rejected. Reintroduces subprocess lifecycle management, readiness handshakes, crash/orphan reconciliation, and cross-process state sync for minimal additional benefit under a single-learner local formative threat model.
- **Retaining a Lightweight Stateless Standalone CLI Mode (`CD-02` Alternative):** Rejected. Preserves a second HTTP bootstrap path, `--output <path>` file-conflict semantics, and dual-mode schema branching (`assessment_id` optional, `objectives: []` conditional).
- **Silent Auto-Migration on Daemon Startup (`S1-10` Alternative):** Rejected. Blurs socket-activated availability with disruptive schema mutations and risks unverified upgrades.

## Consequences
- **Positive:** Eliminates all cross-process quiz orchestration plumbing; keeps agent shells strictly isolated from the encrypted DB and admin operations; closes localhost CSRF/DNS-rebinding vectors (`F-09`); simplifies authoring/CI validation via offline `validate`.
- **Negative / Trade-offs:** Quiz HTTP handlers share OS process memory with `lmsd` (mitigated by strict route/DTO isolation under our formative single-learner threat model); unregistered questionnaires cannot be taken in the browser without registering them in a workspace first.

## Related Decisions
- [ADR-0001: Standalone Local Web Application](./0001-standalone-web-application.md) *(Superseded)*
- [ADR-0002: Harness-Agnostic Process Lifecycle](./0002-harness-agnostic-process-lifecycle.md) *(Superseded)*
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack](./0005-python-fastapi-vite-stack.md)
- [ADR-0008: Two-Product Repository Architecture](./0008-two-product-repository-architecture.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & RFC 8785 JCS Integrity](./0011-immutable-assessments-versioning-and-jcs.md)
- [ADR-0012: Unified Encrypted SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-encrypted-persistence-and-lifecycle.md)

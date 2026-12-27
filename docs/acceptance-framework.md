# Acceptance Criteria Framework

**Repository:** `live-quiz`  
**Architectural Baseline:** [docs/architecture.md](./architecture.md) and active ADRs ([Decision Index](./decisions/README.md): [ADR-0003](./decisions/0003-static-code-challenges.md)–[0005](./decisions/0005-python-fastapi-vite-stack.md), [ADR-0008](./decisions/0008-two-product-repository-architecture.md)–[0012](./decisions/0012-unified-sqlite-persistence-and-lifecycle.md))  
**Status:** Approved (`S3-01`, 2026-12-12)

---

## 1. Purpose, Scope & Deferred Boundaries

This document translates the reconciled unified local LMS architecture into **falsifiable acceptance criteria** for implementation and release verification.

### Verification Boundary Rules
1. **Behavioral & Invariant Focus:** Criteria verify architectural guarantees without prematurely locking deferred implementation details:
   - **`DEF-01`:** Exact JSON field names and `.schema.json` specs (`questionnaire.json`, `rubric.json`, attempt payload, `evaluation.json`).
   - **`DEF-03` *(HTTP/Cookie Contract Implemented; Idle Timeout Deferred)*:** Session capability token transport (`GET /session/bootstrap?token=...` → `HttpOnly; SameSite=Strict; Path=/` cookie `lms_session`), 256-bit entropy, strict `Host`/`Origin`/`Sec-Fetch-Site`/CSP middleware, streaming `413` cap, and HTTP error status codes are implemented in `src/live_quiz/http/app.py`; offline `validate` CLI flags/output schema are implemented in `src/live_quiz/cli.py`. Optional idle/disconnect pause-timeout mechanics remain deferred.
   - **`DEF-04`:** Exact `.learning-workspace` optional metadata fields, `learningctl` subcommand/flag spellings, global CLI JSON format version, JSON response schemas, opt-in `ABANDONED` listing flag, optional read-only export, and `learningctl.md`.
   - **`DEF-05`:** Exact systemd `.socket`/`.service`/`.timer` directives, UDS path/group/modes, private IPC wire framing, XDG runtime/state paths, admin migrate/restore tooling, backup retention count, and optional external off-host backup encryption/sync.
   - **`I9-01`:** Companion skill portability fallbacks, skill-facing CLI usage conventions, and optional Tutor UX guidance.
2. **Pass/Fail Standard:** Every criterion below is either **mechanically falsifiable** (automated test or CI check) or explicitly classified in [Section 8](#8-non-automated-pedagogical-boundaries--testability-notes) as a non-mechanical pedagogical boundary.

---

## 2. Service Boundary, Workspaces & CLI Governance (`ADR-0008`, `ADR-0010`)

| AC ID | Source | Falsifiable Acceptance Criterion | Verification Method | Deferred Params |
| :--- | :--- | :--- | :--- | :--- |
| **`AC-SVC-01`** | `ADR-0010` §1, `architecture.md` §2.1 | **OS Service Isolation (`0600` DB):** Given a provisioned host running `lmsd` under its dedicated OS service account, when an unprivileged learner/agent shell attempts to open or read the SQLite DB file directly on disk, the OS rejects access (`EACCES`). | Integration / OS permission check | Service user & DB path (`DEF-05`) |
| **`AC-SVC-02`** | `ADR-0010` §1 | **Socket-Activation Liveness:** Given an `ACTIVE` quiz attempt in `lmsd`, when the idle-shutdown period elapses with no UDS IPC calls, `lmsd` MUST NOT idle-exit while the attempt remains `ACTIVE`. | Integration / systemd test | Idle timeout directive (`DEF-05`) |
| **`AC-SVC-03`** | `ADR-0010` §4, `architecture.md` §6.2 | **Workspace Resolution & `.git` Non-Fallback:** Given a directory inside a Git repository (`.git` present) with no `.learning-workspace` file in any ancestor directory, when a workspace-scoped `learningctl` command runs, it fails closed without inferring `.git` as a workspace root. When `.learning-workspace` exists in an ancestor, `learningctl` resolves the nearest-ancestor `workspace_id`. | Unit + Integration | Marker metadata fields (`DEF-04`) |
| **`AC-SVC-04`** | `ADR-0010` §4 | **Idempotent `init` & Unregistered Marker Fail-Closed:** Running `learningctl init` in a directory whose `.learning-workspace` already holds a `workspace_id` validly registered in `lmsd` succeeds idempotently without mutating the marker or creating a duplicate workspace. Running `learningctl` against a `.learning-workspace` containing an unknown or malformed `workspace_id` fails closed with `UNREGISTERED_WORKSPACE_MARKER` without overwriting the file or falling back to a parent marker. | Integration | CLI flags & JSON error shape (`DEF-04`) |
| **`AC-SVC-05`** | `ADR-0010` §4 | **`init` Never Recreates Missing Global DB:** Given a host where provisioning has not run or the global DB file is missing, invoking `learningctl init` fails closed (`NOT_PROVISIONED` or `MISSING_OR_LOCKED`) and creates zero database files. | Integration | Provisioning tooling (`DEF-05`) |
| **`AC-SVC-06`** | `ADR-0010` §4 | **5-Class Fail-Closed DB Taxonomy:** Fault-injection tests for unprovisioned host, missing/locked DB, corrupted DB header, outdated DB schema, and newer unsupported DB schema each fail closed with the exact corresponding error class (`NOT_PROVISIONED`, `MISSING_OR_LOCKED`, `CORRUPT`, `MIGRATION_REQUIRED`, `UNSUPPORTED_SCHEMA`) and perform zero silent auto-migration. | Fault-Injection Integration | Exit codes & JSON schema (`DEF-04`) |
| **`AC-SVC-07`** | `ADR-0010` §4, `ADR-0009` §3 | **`status --all` Outside Workspace:** Invoking `learningctl status --json --all` in a directory with no `.learning-workspace` in any ancestor succeeds and returns a valid read-only status payload. | Integration | JSON schema (`DEF-04`) |
| **`AC-SVC-08`** | `ADR-0010` §5 | **Agent/Admin Privilege Cutoff & CLI Format Version:** Every `learningctl --json` command includes the single global CLI JSON format version. Agent-facing `learningctl` exposes zero commands to run host provisioning, DB schema migrations, or backup restores. | Unit + CLI Surface Test | Version field name & CLI grammar (`DEF-04`) |
| **`AC-SVC-09`** | `ADR-0008`, `ADR-0010` §3 | **AI-Agnostic LMS & Registry-Only Execution:** The LMS codebase contains zero LLM provider SDK imports, prompt templates, or standalone `--questionnaire <path> --output <path>` execution paths. | Static / CI Import Check | N/A |

---

## 3. Blind-Pass Isolation, Localhost HTTP Hardening & UDS Rubric Gate (`ADR-0003`, `ADR-0004`, `ADR-0005`, `ADR-0010`)

| AC ID | Source | Falsifiable Acceptance Criterion | Verification Method | Deferred Params |
| :--- | :--- | :--- | :--- | :--- |
| **`AC-SEC-01`** | `ADR-0004` §1, `architecture.md` §5.2 | **HTTP Route & DTO Blind-Pass Isolation:** Given a registered `(Q, R)` assessment with an `ACTIVE` session, inspecting every quiz HTTP endpoint response (HTML, JSON, error responses, static assets) confirms zero rubric fields (`expected answers`, `criteria`, `failure modes`, `misconception signatures`), zero grading logic, and zero data from other workspaces or assessments are ever serialized or reachable. | Automated HTTP/DTO Isolation Suite | Exact field names (`DEF-01`) |
| **`AC-SEC-02`** | `ADR-0004` §2, `ADR-0010` §1 | **Server-Side UDS Rubric State Gate:** Requesting `rubric.json` via `learningctl` without a terminal `attempt_id` fails closed. Requesting `rubric.json` for a valid terminal `attempt_id` while *any* `ACTIVE` or `PAUSED` attempt exists for the same `assessment_id` fails closed. Requesting `rubric.json` for a terminal `attempt_id` when no `ACTIVE`/`PAUSED` attempt exists for that `assessment_id` succeeds. | Integration | CLI subcommand spelling (`DEF-04`) |
| **`AC-SEC-03`** | `ADR-0005`, `ADR-0010` §2 | **Static Loopback Listener & Unauthenticated Rejection:** `lmsd`'s HTTP server binds exclusively to loopback (`127.0.0.1` / `::1`). When no session is active—or when a request lacks a valid session token—all HTTP endpoints reject the request (`403`/`404`). | Security / HTTP Test | Exact status code (`DEF-03`) |
| **`AC-SEC-04`** | `ADR-0005`, `ADR-0010` §2 | **Single Active Session Cardinality:** Given one `ACTIVE` quiz attempt in `lmsd`, attempting to start or resume a second quiz attempt fails closed until the first attempt is `PAUSED` or terminal. | Integration | Error code (`DEF-04`) |
| **`AC-SEC-05`** | `ADR-0005`, `ADR-0010` §2 | **`Host`/`Origin` & Session Capability Token Lifecycle:** (a) Requests with forged/mismatched `Host` or cross-origin `Origin` headers are rejected; (b) single-use bootstrap launch URLs cannot be redeemed a second time and responses include `Referrer-Policy: no-referrer`; (c) pausing or terminating an attempt immediately invalidates its session token (subsequent HTTP reads/mutations fail); (d) resuming a `PAUSED` attempt mints a distinct fresh single-use session token. | Security / HTTP Test | Token transport & entropy (`DEF-03`) |
| **`AC-SEC-06`** | `ADR-0005`, `architecture.md` §5.2 | **SPA XSS & CSP Hardening:** HTTP responses serving the SPA include `Content-Security-Policy` enforcing `default-src 'self'`, disallowing `unsafe-inline` scripts, and restricting `connect-src 'self'`. Rendering Markdown containing `<script>`/`onerror` payloads or Mermaid diagrams with click/HTML directives produces sanitized output with zero script execution (Mermaid `securityLevel: 'strict'`). | Security / Browser E2E Test | N/A |
| **`AC-SEC-07`** | `ADR-0003`, `ADR-0005` | **Static Code Challenges & Offline SPA Assets:** Code challenges render in CodeMirror with read-only preamble and editable buffer, expose zero "Run" or local code-execution endpoints, and load zero external CDN network requests when the SPA is opened offline. | Browser E2E / Network Audit | N/A |

---

## 4. Assessment Contracts, Atomic Registration & Relational Integrity (`ADR-0004`, `ADR-0011`)

| AC ID | Source | Falsifiable Acceptance Criterion | Verification Method | Deferred Params |
| :--- | :--- | :--- | :--- | :--- |
| **`AC-CON-01`** | `ADR-0004` §3, `ADR-0011` §3 | **Recursive `extra="forbid"` & `strict=True` Validation:** Passing an undeclared evaluation field (e.g. `answer_key`, `rubric_criteria`) at root, question, option, or nested input-block depth—or passing an invalidly typed scalar (e.g. string `"600"` or float `600.0` for an integer field)—is rejected by both offline `validate` and `lmsd` registration. | Unit Negative-Nesting Suite | Exact schema fields (`DEF-01`) |
| **`AC-CON-02`** | `ADR-0011` §1, §4 | **Flat Identity, No `assessment_version` & Required `objectives`:** Submitting a questionnaire or attempt payload containing `assessment_version` is rejected fail-closed (`extra="forbid"`). Submitting a questionnaire with missing, `null`, or empty `objectives` (`[]`) is rejected (`min_length=1`). | Unit + Integration | Exact field names (`DEF-01`) |
| **`AC-CON-03`** | `ADR-0011` §2, `ADR-0010` §3 | **Single-Transaction Atomic Registration & Offline `validate`:** (a) Offline `validate` validates `(Q, R)` with `lmsd` stopped and zero DB access; (b) `learningctl register Q R` allocates `assessment_id` and commits `AVAILABLE` in one `BEGIN IMMEDIATE` transaction; (c) injecting a validation or foreign-key failure during registration rolls back completely, leaving zero partial assessment rows in SQLite. | Integration / Fault-Injection | CLI flags (`DEF-03`, `DEF-04`) |
| **`AC-CON-04`** | `ADR-0011` §1, §4 | **Immutability & No In-Place Rewrites / `clone-upgrade`:** `learningctl` exposes zero commands to edit a registered `(Q, R)` pair in place or mechanically clone-upgrade an existing assessment. Re-registering modified content produces a distinct `assessment_id` with zero parent/child lineage metadata. | CLI Surface + Integration | N/A |
| **`AC-CON-05`** | `ADR-0011` §4 | **Fail-Closed `schema_version`:** Submitting or executing a questionnaire with `schema_version != 1` (e.g. `2`, `0`, `"1"`, or omitted) fails closed with `UNSUPPORTED_SCHEMA_VERSION`. | Unit + Integration | Error shape (`DEF-03`, `DEF-04`) |
| **`AC-CON-06`** | `ADR-0011` §1 | **Global Catalog & Workspace-Scoped Assessment Provenance:** A competency/objective created in Workspace A can be referenced by an assessment registered in Workspace B (M:N links), while each registered assessment retains its originating `workspace_id`. | Integration | CLI grammar (`DEF-04`) |
| **`AC-CON-07`** | `ADR-0011` §3, `ADR-0012` §1 | **Relational 4-Way Integrity & `1:1` `attempt_id` Evaluation Uniqueness:** (a) SQLite enforces `PRAGMA foreign_keys = ON` across `(Q, R, attempt, evaluation)`; (b) submitting an `evaluation` for an `attempt_id` binds `1:1` to that `attempt_id` (cannot bind Attempt 1's evaluation to Attempt 2 of the same `assessment_id`); (c) retrying an identical `evaluation` submission for the same `attempt_id` succeeds idempotently, while submitting a conflicting payload for an already-evaluated `attempt_id` fails closed. | Integration | Canonical equality rule (`DEF-01`/`DEF-04`) |

---

## 5. Runtime Timing, Crash Recovery & Response State Triad (`ADR-0005`, `ADR-0012`, `architecture.md` §4–§6)

| AC ID | Source | Falsifiable Acceptance Criterion | Verification Method | Deferred Params |
| :--- | :--- | :--- | :--- | :--- |
| **`AC-TIM-01`** | `ADR-0005`, `ADR-0012` §2 | **Monotonic Active Time & Immutable Budget:** Given an `ACTIVE` attempt with `time_limit_ns`, stepping wall-clock time forward or backward does not alter `accumulated_active_ns`. While `PAUSED`, `accumulated_active_ns` does not advance. Resuming an attempt preserves its original `time_limit_ns` regardless of changed defaults. | Unit (mocked clock) + Integration | N/A |
| **`AC-TIM-02`** | `ADR-0005` | **Lazy Serialized Deadline Admission:** Given an `ACTIVE` attempt whose elapsed `CLOCK_MONOTONIC` active time reaches `time_limit_ns` (with zero background watchdog running), the next session read, autosave, submit, or `learningctl status` call evaluates the deadline inside `BEGIN IMMEDIATE`, rejects any late answer mutation, atomically commits `TIMED_OUT`, and invalidates the session token. | Unit + Concurrency Test | N/A |
| **`AC-TIM-03`** | `ADR-0005`, `ADR-0012` §2 | **Crash / Reboot Startup Reconciliation & Bounded Checkpoints:** While an attempt is `ACTIVE` without user autosaves, `lmsd` persists `accumulated_active_ns` at least once per configured checkpoint interval. If `lmsd` is killed (`SIGKILL`) or restarts with a reset monotonic clock while an attempt is `ACTIVE`, startup reconciliation atomically transitions that attempt to `PAUSED` at its last committed `accumulated_active_ns` with zero negative/underflow elapsed-time corruption. | Fault-Injection Integration | Checkpoint interval constant (`DEF-03`) |
| **`AC-TIM-04`** | `architecture.md` §4.1, `ADR-0012` §2 | **Response State Triad & Absorbing Terminal States:** (a) Untouched items remain `UNANSWERED` (`null`); acknowledged autosaves persist as `DRAFT`; explicit confirmations (including explicit blank confirmations) persist as `SUBMITTED`. `DRAFT` autosave rejects downgrading an already-`SUBMITTED` response (`INVALID_STATE_TRANSITION`), while explicit `SUBMITTED` updates remain allowed. (b) `COMPLETED` succeeds only on explicit final submit when every item is `SUBMITTED`. (c) `TIMED_OUT` and `CLOSED_EARLY` commit cleanly for *any* mix of `SUBMITTED`, `DRAFT`, and `UNANSWERED` items—including when all items are `SUBMITTED` and time expires during review. (d) Once any terminal state commits, all subsequent autosave, submit, pause, or competing terminal transitions are rejected. | Unit + Integration | Exact payload fields (`DEF-01`) |
| **`AC-TIM-05`** | `ADR-0005` | **SPA Presentation & Visibility Resync:** When the browser tab is hidden, local countdown ticks pause; when `document.visibilityState` returns to `'visible'`, the SPA immediately fetches current session state from `lmsd` to resynchronize without continuous background polling. | Browser E2E Test | Endpoint path (`DEF-03`) |

---

## 6. Interaction Lifecycle, Consolidation & Verified Backups (`ADR-0012`, `architecture.md` §6)

| AC ID | Source | Falsifiable Acceptance Criterion | Verification Method | Deferred Params |
| :--- | :--- | :--- | :--- | :--- |
| **`AC-PER-01`** | `ADR-0012` §1, §3 | **3-State Interaction Disposition & Canonical Purity:** Terminating an attempt atomically creates a `1:1` `OPEN` interaction. Mastery/competency queries return zero rows from `OPEN` or `ABANDONED` interactions—only `CONSOLIDATED` records contribute to mastery. Contextual observations (`INTRODUCED`, `EXPLORED`, `PRACTICED`) can be appended independently of quiz attempts without creating mastery records. | Integration | Query CLI grammar (`DEF-04`) |
| **`AC-PER-02`** | `ADR-0012` §3 | **Derived Sub-Phases & Nullable `deferred_at`:** For an `OPEN` interaction, `learningctl status` derives `awaiting_evaluation` when no `evaluation` row exists for `attempt_id` and `awaiting_debrief` once the `evaluation` row exists—without mutating the DB. Setting `deferred_at` records learner deferral while keeping the persisted disposition `OPEN`. | Integration | JSON schema (`DEF-04`) |
| **`AC-PER-03`** | `ADR-0012` §3 | **Pre-Evaluation & Reversible Abandonment:** A learner can explicitly transition an `OPEN` interaction (whether in `awaiting_evaluation` or `awaiting_debrief`) to `ABANDONED`. `ABANDONED` interactions are omitted from default `learningctl status` and `--all`, remain discoverable via the opt-in listing mode (`DEF-04`), retain their attempt/evaluation/checkpoint payloads, never auto-revive, and transition back to `OPEN` only on explicit learner request. | Integration | Opt-in CLI flag (`DEF-04`) |
| **`AC-PER-04`** | `ADR-0012` §3 | **Relational Consolidation Idempotency (`UNIQUE(attempt_id)`):** Consolidating an `OPEN` interaction with valid relational `(Q, R, attempt_id, evaluation)` links atomically transitions it to `CONSOLIDATED`. Retrying consolidation for the same `attempt_id` is blocked by `UNIQUE(attempt_id)` and returns `ALREADY_CONSOLIDATED` with zero duplicate mastery rows. | Integration | Response JSON shape (`DEF-04`) |
| **`AC-BKP-01`** | `ADR-0012` §4, `architecture.md` §6.2 | **Verified Same-Filesystem Online Backup & Event-Loop Non-Blocking:** Triggering a backup (pre-migration or via external `.timer`) runs off the `asyncio` event loop (HTTP/UDS latency remains responsive), stages via `conn.backup()` on the same filesystem as the destination, runs `PRAGMA quick_check`, `fsync`s the staged file, atomically promotes via `os.replace()`, and `fsync`s the parent directory. Injecting a `quick_check` or write failure discards the staged file and leaves the last verified backup intact. | Fault-Injection Integration | Backup paths, timer & retention (`DEF-05`) |

---

## 7. Reference Skills & Pedagogical Contracts (`ADR-0008`, `ADR-0009`, `architecture.md` §2–§3, §7)

| AC ID | Source | Falsifiable Acceptance Criterion | Verification Method | Deferred Params |
| :--- | :--- | :--- | :--- | :--- |
| **`AC-SKL-01`** | `ADR-0008`, `ADR-0009` §1–§2 | **Four Portable Skills & Zero Host/Harness Lock-In:** `skills/` contains the four modular skills (`learning-objectives`, `quiz-designer`, `quiz-evaluator`, `tutor`) with zero hardcoded personal filesystem paths, zero mandatory external note-vault writes, zero direct SQLite/UDS access instructions, and zero mandatory proprietary subagent API calls. | Static / Skill Audit | Portability fallbacks (`I9-01`) |
| **`AC-SKL-02`** | `ADR-0009` §3–§4, `architecture.md` §3 | **Skill Role Boundaries:** (a) `tutor` initializes with one read-only `learningctl status --json --all` (no polling loop), performs zero cryptographic hashing, obtains explicit learner consent before registration/reassessment, and saves structured debrief checkpoints (never chat transcripts); (b) `quiz-evaluator` receives only `(R, attempt)` for a terminal `attempt_id` (zero chat history), performs zero SHA-256 hex verification, grades `DRAFT` work without automatic penalty while disclosing draft provenance, and reports `UNANSWERED` as absence of evidence without inferring misconception. | Skill Contract Audit + E2E Eval Fixtures | `learningctl.md` conventions (`DEF-04`, `I9-01`) |

---

## 8. Non-Automated Pedagogical Boundaries & Testability Notes

The following architectural statements are intentionally **non-mechanical** or require concrete parameter values from `DEF-01` / `DEF-03`–`DEF-05` before test implementation:

1. **Bounded Socratic Debrief (~1–3 Follow-Up Turns — `ADR-0009` §5):** Explicitly a facilitation guideline, **not** a hard technical turn counter. Implementers MUST NOT add a runtime turn-limit cutoff; verified via skill prompt review (`AC-SKL-02`).
2. **Semantic Answer Leakage Across Prompt Text (`ADR-0004` §5):** Structural validation (`AC-CON-01`) rejects undeclared rubric fields, but semantic clue-freeness in authored prose is an authoring responsibility, not an automated runtime gate.
3. **Same-UID UDS Caller Persona Boundary (`ADR-0004` §2):** Because all local skills run under the learner's OS UID, `lmsd` enforces the **attempt state gate** (`AC-SEC-02`) rather than authenticating caller persona names.
4. **Parameterized Thresholds Deferred to `DEF-01` / `DEF-03`–`DEF-05`:**
   - `AC-TIM-03` requires `DEF-03` to pick the exact periodic timing checkpoint interval (e.g. 1–5 seconds) before writing the crash-loss upper-bound assertion.
   - `AC-CON-07` requires `DEF-01`/`DEF-04` to specify canonical equality for idempotent `evaluation` retries (e.g. normalized JSON equality after strict Pydantic validation).
   - `AC-BKP-01` requires `DEF-05` to define backup directory layout, systemd `.timer` cadence, and retention count.

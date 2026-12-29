# Unified Local LMS & Interactive Assessment Architecture Specification

**Repository:** `live-quiz`  
**Products:** Unified Local LMS (`lmsd` daemon + `lmsd-admin` operator CLI + `learningctl` CLI + bundled SPA + offline `validate`) & Reference Skills Collection (`skills/`)  
**Status:** Architecture Baseline ([Decision Index](./decisions/README.md): [ADR-0003](./decisions/0003-static-code-challenges.md)–[0005](./decisions/0005-python-fastapi-vite-stack.md), [ADR-0008](./decisions/0008-two-product-repository-architecture.md)–[0012](./decisions/0012-unified-sqlite-persistence-and-lifecycle.md))

---

## 1. Problem Definition & Core Intent

Conversational AI tutoring in chat interfaces lacks an invariant assessment contract. During freeform dialogues, each response mutates conversational context, leading to prompt drift, non-deterministic difficulty adjustments, and conversational generosity. Tutors cannot reliably measure performance against an uncompromised standard because the measurement instrument shifts in response to learner struggle.

This system resolves that by decoupling **pedagogical authoring, evaluation, and Socratic debriefing** (handled by portable AI agent skills in `skills/`) from **assessment persistence, administration, and longitudinal mastery state** (handled by an AI-agnostic **unified local LMS**: `lmsd` + `learningctl` + bundled SPA).

```mermaid
flowchart TD
    subgraph Skills["Portable Reference Skills (skills/)"]
        LO["learning-objectives"]
        QD["quiz-designer"]
        TU["tutor (3-Stage Socratic Debrief)"]
        EV["quiz-evaluator (Context-Isolated)"]
    end

    VAL["Offline validate (Pydantic strict + extra=forbid)"]
    CTL["learningctl CLI (Black-Box, --json)"]

    subgraph LMS["Unified Local LMS Daemon (lmsd — Dedicated OS Service User)"]
        IPC["Private Typed UDS IPC\n(Rubric State Gate per terminal attempt_id)"]
        DB[("Single Stdlib SQLite DB (WAL, 0600, FKs ON)\n• Global Competencies/Objectives + Immutable (Q, R)\n• Active/Paused Attempts (max 1 ACTIVE)\n• Pre-Consolidation Payloads (OPEN / ABANDONED)\n• Canonical CONSOLIDATED Ledger & Observations")]
        HTTP["Static Token-Gated Loopback HTTP\n(127.0.0.1 / ::1, Session Capability Token, CSP,\nPublic Questionnaire DTOs Only)"]
        BKP["Verified SQLite Online Backups\n(systemd .timer / pre-migration, quick_check)"]
    end

    ADM["lmsd-admin CLI (Out-of-Band Operator)"]
    SPA["Learner Browser SPA (Vite / React / TypeScript / KaTeX / Mermaid / CodeMirror)"]

    QD -->|"Schema check"| VAL
    LO & QD & TU & EV -->|"Narrow CLI only"| CTL
    CTL --> IPC
    IPC --> DB
    ADM -.->|"provision · migrate · backup · restore"| DB
    ADM -.->|"--keep pruning"| BKP
    DB --- BKP
    DB -->|"Active Session Public Q DTOs"| HTTP
    HTTP <-->|"Answers & Submit"| SPA
```

---

## 2. System Responsibilities & Boundaries

Per [ADR-0008](./decisions/0008-two-product-repository-architecture.md) and [ADR-0010](./decisions/0010-unified-local-lms-service.md), the repository distributes two decoupled products:

1. **The Unified Local LMS (`lmsd` + `lmsd-admin` + `learningctl` + bundled SPA + offline `validate`):** An AI-agnostic local assessment engine and SQLite learning registry running on Linux. It owns the global competency/objective catalog, immutable `(questionnaire.json, rubric.json)` pairs—hereafter **`(Q, R)`**—workspace provenance, active quiz sessions, server-authoritative monotonic timing, pre-consolidation records, canonical mastery consolidation, and verified SQLite online backups.
2. **The Reference Skills Collection (`skills/`):** Four portable markdown agent skills (`learning-objectives`, `quiz-designer`, `quiz-evaluator`, `tutor`) that interact with `lmsd` strictly through the black-box `learningctl` CLI ([ADR-0009](./decisions/0009-modular-portable-reference-skills.md)).

### 2.1 Component Boundaries

| Component | Responsibility | Inputs | Outputs | Core Invariants |
| :--- | :--- | :--- | :--- | :--- |
| **`lmsd` (Unified LMS Daemon)** | Runs under dedicated OS service user (`0600` DB); owns stdlib `sqlite3` DB, UDS IPC, systemd `LISTEN_FDS` socket activation, active-session-guarded `--idle-timeout-s`, static token-gated loopback HTTP, and off-loop verified backups. | UDS IPC from `learningctl`; loopback HTTP from SPA | Public questionnaire DTOs; ACID DB transactions; verified SQLite backups | Route/DTO blind-pass isolation ([ADR-0004](./decisions/0004-questionnaire-rubric-separation.md)); UDS rubric state gate; loopback HTTP hardening & CSP ([ADR-0005](./decisions/0005-python-fastapi-vite-stack.md)); max 1 `ACTIVE` session; no idle-exit while `ACTIVE`. |
| **`lmsd-admin` (Out-of-Band Operator CLI)** | Handles `provision`, `health`, `migrate --backup-dir`, `backup --keep`, and `restore --pre-restore-backup-dir` outside the daemon (`src/live_quiz/admin_cli.py`). | Operator/systemd timer commands, `--db-path`, backup paths | Structured JSON (`cli_schema_version: 1`) or plain-text status | Runs out-of-band under the service/operator account; strictly unreachable from `learningctl` (`AC-SVC-08`); fails closed on corrupt, locked, or schema-incompatible DBs. |
| **`learningctl` (Agent-Facing CLI)** | Narrow domain CLI over UDS IPC (`--json` with single global CLI format version). | Agent/user commands, `.learning-workspace` | Structured JSON (`status`, session launch URL, `(R, attempt)` for terminal `attempt_id`, consolidation status) | Black-box CLI contract ([`learningctl.md`](./learningctl.md) and `--help`); excludes host provisioning, DB migration, and backup restore; `status --all` succeeds outside a workspace. |
| **Offline `validate`** | Standalone authoring/CI validator running Pydantic `strict=True` + `extra="forbid"` checks without touching `lmsd` or DB. | `questionnaire.json`, `rubric.json` | Validation result (and optional stdlib audit fingerprint) | Single uniform validation mode; no daemon or DB required. |
| **`learning-objectives`** | Formulates observable, assessable competencies; queries global catalog via `learningctl` to propose new objectives and M:N links. | Topic / Goals / Context, global catalog | Proposed objectives & evidence criteria | Canonical identity established by `lmsd` once committed via `learningctl`; separates intention from demonstration. |
| **`quiz-designer`** | Compiles a learner-approved **Assessment Brief** (scope summary specifying target objectives, context, and difficulty) into coordinated `(Q, R)` contracts; uses offline `validate` and registers atomically via `learningctl`. | Assessment Brief, learner history | Registered `AVAILABLE` `(Q, R)` pair | Max 3-question chains; independent rubrics; explicit behavioral authoring; `objectives` (`min_length=1`). |
| **`quiz-evaluator`** | Context-isolated post-hoc evaluation of a terminal attempt against its frozen rubric. | `(R, attempt)` retrieved via `learningctl` for a terminal `attempt_id` | `evaluation` bound to `attempt_id`, submitted via `learningctl` | Fresh context (zero chat history); zero SHA-256 hex verification; evaluates `DRAFT` evidence without penalty. |
| **`tutor`** | Facilitates learning, runs read-only `learningctl status` once at init, obtains learner consent, leads bounded Socratic debrief, commits consolidation. | Learner dialogue, `learningctl status` & history | Consolidated learning interaction & observations | Zero crypto in `tutor`; explicit learner consent before registration or reassessment. |

---

## 3. End-to-End Assessment Lifecycle

The following sequence traces how a quiz moves across skills, `learningctl`, `lmsd`, and the browser SPA:

1. **Initialization & Scoping (`tutor` + `learning-objectives`):** At session start, `tutor` runs read-only `learningctl status --json --all` once (no polling). When new curriculum targets are needed, `learning-objectives` queries the global catalog via `learningctl` and proposes competencies/objectives; once the learner approves, `tutor` (or `learning-objectives`) commits them via `learningctl` so `lmsd` assigns canonical `learning_objective_id`s.
2. **Assessment Brief Approval (`tutor` + Learner):** `tutor` compiles a candidate Assessment Brief calibrated from prior history and obtains explicit learner approval before authoring begins.
3. **Authoring & Atomic Registration (`quiz-designer` → `learningctl` → `lmsd`):** `tutor` hands the approved Assessment Brief to `quiz-designer` (in a subagent or sequential context, depending on the agent harness; see `I9-01`). `quiz-designer` authors `(Q, R)`, runs offline `validate`, and calls `learningctl assessment register --questionnaire <path> --rubric <path>`. `lmsd` validates both contracts, allocates `assessment_id`, and commits `AVAILABLE` in one atomic transaction.
4. **Session Launch (`tutor` → `learningctl` → Browser SPA):** With explicit learner consent, `tutor` (or the learner directly) invokes `learningctl` to start an attempt. `lmsd` creates an `ACTIVE` attempt, mints a single-use **session capability token**, and returns the launch URL. `learningctl` outputs the URL for the learner to open in their browser (no background polling by `tutor`).
5. **Blind Pass & Termination (Learner ↔ `lmsd` HTTP):** The SPA redeems the single-use launch URL, renders public questionnaire DTOs only, and saves answers/pauses to `lmsd`. When the learner explicitly submits, closes early, or exhausts `time_limit_ns`, `lmsd` atomically commits the terminal attempt state, invalidates the session token, and opens a `1:1` post-attempt `OPEN` interaction.
6. **Learner Return & Evaluation Handoff (`tutor` → `quiz-evaluator`):** When the learner returns to chat, `tutor` runs `learningctl status` to observe the terminal `attempt_id` (`OPEN`, derived sub-phase `awaiting_evaluation`) and invokes `quiz-evaluator` in a **fresh, history-free context** passing only the `attempt_id`.
7. **Context-Isolated Grading (`quiz-evaluator` → `learningctl` → `lmsd`):** `quiz-evaluator` fetches `(R, attempt)` for that terminal `attempt_id` via `learningctl` (enforced by `lmsd`'s UDS rubric state gate), grades responses against `R`, and submits the `1:1` `attempt_id`-bound `evaluation` via `learningctl`.
8. **Three-Stage Socratic Debrief & Consolidation (`tutor` → `learningctl` → `lmsd`):** `tutor` reads the evaluation via `learningctl`, conducts the bounded Socratic debrief (persisting structured checkpoints if interrupted), and commits `CONSOLIDATED` atomically via `learningctl` alongside any contextual observations.

---

## 4. Immutable Assessment Pairs, Contract Versioning & Relational Integrity

Per [ADR-0011](./decisions/0011-immutable-assessments-and-relational-integrity.md), assessments follow four core contracts and relational/versioning invariants:

### 4.1 Four Versioned Contracts
1. **`questionnaire.json` (Public Presentation Contract):** Contains integer `schema_version` (starting at `1`), explicit `objectives` (`min_length=1`), timing policy, question IDs, markdown prompts, Mermaid diagrams, KaTeX equations, interaction primitives, options, and code stubs. Enforces recursive `extra="forbid"` and `strict=True` across all nested Pydantic models ([ADR-0004](./decisions/0004-questionnaire-rubric-separation.md)).
2. **`rubric.json` (Private Evaluation Contract):** Contains expected answers, observable criteria (Complete / Partial / Insufficient), failure modes, misconception signatures, and deterministic mappings to canonical `learning_objective_id`s. Stored inside `lmsd`'s SQLite DB and supplied only to `quiz-evaluator` via `learningctl` for a specific terminal `attempt_id` when no `ACTIVE`/`PAUSED` attempt exists for that `assessment_id`.
3. **Attempt Record (Durable Execution Evidence):** Persisted inside `lmsd`'s unified DB ([ADR-0012](./decisions/0012-unified-sqlite-persistence-and-lifecycle.md)). Records `attempt_id`, `assessment_id`, `schema_version` provenance (`DEF-01`), `workspace_id`, terminal status (`COMPLETED`, `CLOSED_EARLY`, `TIMED_OUT`), active/wall-clock durations, and responses preserving question-to-objective references verbatim. Every response records its state via the **Response State Triad**:
   - `SUBMITTED`: Explicitly confirmed by the learner (including explicit blank submissions).
   - `DRAFT`: Latest acknowledged autosave payload preserved at termination (represents acknowledged learner input; untouched empty fields remain `UNANSWERED`).
   - `UNANSWERED`: Zero acknowledged learner input recorded (payload is `null`).
   - *Lifecycle Constraints:* `COMPLETED` requires explicit final submission with every item in `SUBMITTED` state. `CLOSED_EARLY` and `TIMED_OUT` decouple termination from per-item states and may commit with any combination of `SUBMITTED`, `DRAFT`, and `UNANSWERED` items (including all-`SUBMITTED` if time expires while reviewing). Once a terminal state commits under `BEGIN IMMEDIATE`, it is immutable.
4. **`evaluation` Record (Diagnostic Assessment Report):** Submitted by `quiz-evaluator` via `learningctl`, explicitly bound to `attempt_id` with `1:1` uniqueness. Contains criterion-level attainment correlated deterministically to canonical objective references, failure-mode classifications (`CONCEPTUAL`, `LOGICAL`, `SYNTACTIC`, `OMISSION`, `REGRESSION`), misconception hypotheses, and debrief probes.
   - *Response State Triad Rules:* Explicit blank `SUBMITTED` is graded as an intentional empty response; `DRAFT` is evaluated as available learning evidence without automatic penalty (disclosing draft provenance and never speculating on unwritten thoughts); `UNANSWERED` reports absence of evidence without inferring misconception.

### 4.2 Flat Identity, Atomic Registration & Relational Integrity
- **No `assessment_version` or Lineage:** Modifying either `Q` or `R` requires registering a fresh pair under a new flat `assessment_id`. `assessment_version` is omitted from day one and rejected fail-closed (`extra="forbid"`). Competencies and objectives live in a global catalog; longitudinal mastery is tracked exclusively via M:N `learning_objective_id` links.
- **Single-Transaction Atomic Registration:** `learningctl assessment register --questionnaire <path> --rubric <path>` executes in one `BEGIN IMMEDIATE` transaction inside `lmsd`, validating `(Q, R)` strictly, allocating `assessment_id`, and committing `AVAILABLE` (the sole active state of a registered assessment) atomically, rolling back on any failure.
- **Relational 4-Way Integrity:** `PRAGMA foreign_keys = ON`, immutable rows, and `1:1` `attempt_id` evaluation uniqueness enforce 4-way `(Q, R, attempt, evaluation)` correspondence natively in SQLite. Optional audit fingerprints on `Q` use stdlib `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)` + `SHA-256`.
- **Simple Fail-Closed Versioning:** `questionnaire.json` uses integer `schema_version: 1`, failing closed (`UNSUPPORTED_SCHEMA_VERSION`) on unknown versions. All assessment-significant configuration must be explicitly authored; in-place pair rewrites and `clone-upgrade` commands are prohibited.

---

## 5. Assessment Administration, Security & Timing Model

### 5.1 Composable Interaction Primitives & Chaining
- Four canonical primitives rendered by the offline Vite (React + TypeScript) SPA ([ADR-0005](./decisions/0005-python-fastapi-vite-stack.md)): `select` (radio/checkbox), `text` (single/multi-line markdown), `code` (static **CodeMirror** editor with **zero runtime code execution**, [ADR-0003](./decisions/0003-static-code-challenges.md)), and `mapping` (ordering/association).
- Maximum **3 questions per chain**; shared stimulus allowed, with independent rubrics and sufficient canonical context to prevent compound penalization.

### 5.2 Blind Pass, Route/DTO Isolation, UDS State Gate & Localhost HTTP Hardening
- **Blind Pass ([ADR-0004](./decisions/0004-questionnaire-rubric-separation.md)):** Zero immediate correctness feedback or hints during administration.
- **Route/DTO Isolation:** Quiz HTTP handlers inside `lmsd` serialize only the single active session's public questionnaire DTOs and accept response mutations, with zero access to `rubric.json`, grading logic, or unrelated workspaces/assessments.
- **UDS Rubric State Gate:** Rubric retrieval via `learningctl` is scoped strictly to a specific terminal `attempt_id` and fails closed if any `ACTIVE` or `PAUSED` attempt exists for that `assessment_id`.
- **Static Loopback Listener & Session Cardinality ([ADR-0005](./decisions/0005-python-fastapi-vite-stack.md), [ADR-0010](./decisions/0010-unified-local-lms-service.md)):** `lmsd` runs a static loopback listener (`127.0.0.1` / `::1`) rejecting unauthenticated requests when no session is active, and enforces **at most one `ACTIVE` session daemon-wide**.
- **Origin & Session Capability Token Lifecycle:** HTTP routes validate `Host` and `Origin` headers and require an unguessable session capability token with single-use bootstrap redemption and `Referrer-Policy: no-referrer`. Session tokens are invalidated immediately on pause or termination and freshly minted on resume.
- **Browser Hardening:** `lmsd` serves a strict CSP (`default-src 'self'`, no `unsafe-inline` scripts, `connect-src 'self'`), sanitizes rendered Markdown HTML, and configures Mermaid with `securityLevel: 'strict'`.

### 5.3 Lazy Server-Authoritative Monotonic Timing & Crash Recovery
- Active time accumulates via `CLOCK_MONOTONIC` (`accumulated_active_ns` against immutable `time_limit_ns`, halting during OS suspend) with bounded periodic checkpoints while `ACTIVE` ([ADR-0005](./decisions/0005-python-fastapi-vite-stack.md)).
- No background `asyncio` watchdog is needed: every session read, autosave, submit, or `learningctl status` call evaluates the deadline lazily inside `BEGIN IMMEDIATE` after acquiring the write lock.
- On `lmsd` startup after crash or reboot, any attempt found `ACTIVE` from a prior process/boot atomically transitions to `PAUSED` at its last committed `accumulated_active_ns`.
- The browser SPA pauses visual ticks when hidden and resyncs via Page Visibility on return.

---

## 6. Unified SQLite Persistence, Lifecycle & Verified Backups

Per [ADR-0012](./decisions/0012-unified-sqlite-persistence-and-lifecycle.md), `lmsd` owns **one OS-wide stdlib `sqlite3` database** (WAL mode, `PRAGMA foreign_keys = ON`, `0600` dedicated OS service-user permissions) with strict logical table separation:

1. **Global Catalog & Immutable Definitions:** Global competencies/objectives, workspaces (resolved via `.learning-workspace`), and immutable registered `(Q, R)` pairs (`AVAILABLE`).
2. **Active & Paused Attempts:** In-progress answers, monotonic timing checkpoints, and direct foreign-key reference to `assessment_id`.
3. **Pre-Consolidation Payloads:** Terminal attempts, `1:1` `attempt_id`-bound evaluations, and structured debrief checkpoints (never chat transcripts). Retained across `ABANDONED` without auto-revival.
4. **Canonical Consolidated Ledger & Contextual Observations:** Finalized `CONSOLIDATED` mastery records derived from assessments, plus append-only contextual observations (`INTRODUCED`, `EXPLORED`, `PRACTICED`) that `tutor` may record via `learningctl` independently of quiz attempts during regular learning dialogues. Mastery queries read exclusively from these `CONSOLIDATED` records.

### 6.1 Lifecycle & State Model
- **Assessment State:** Registered assessments are immutable; `AVAILABLE` is their sole active state once atomically committed (encoded by row existence in `assessments` with no single-value `status` column in v1; `learningctl` projects `AVAILABLE` at the DTO boundary).
- **Attempt State (`attempt_id`):**
  - `ACTIVE → PAUSED`: Explicit learner pause, `lmsd` crash/reboot startup reconciliation, or optional idle/disconnect timeout (`DEF-03`); immediately invalidates the session token.
  - `PAUSED → ACTIVE`: Explicit learner resume via `learningctl`, minting a fresh single-use session capability token.
  - `ACTIVE / PAUSED → CLOSED_EARLY`: Explicit learner early termination (in the SPA or via `learningctl`).
  - `ACTIVE → TIMED_OUT`: Lazy deadline enforcement inside `BEGIN IMMEDIATE` when elapsed monotonic active time reaches `time_limit_ns`.
  - `ACTIVE → COMPLETED`: Explicit final submission with every item in `SUBMITTED` state.
- **Interaction State (`1:1` post-attempt workflow wrapper attached to one terminal `attempt_id`; reassessment creates a new `attempt_id` and interaction):**
  - **Three Persisted Dispositions:** `OPEN` (with nullable `deferred_at` timestamp for learner-deferred debriefs), `CONSOLIDATED`, and `ABANDONED` (reversible on explicit learner request; hidden from default `status` and `--all`, discoverable via `--include-abandoned`).
  - **Derived Read-Only Sub-Phases:** For `OPEN` interactions, `learningctl status` derives `awaiting_evaluation` (terminal attempt present, `evaluation` row absent) vs. `awaiting_debrief` (both present) purely from DB state with zero mutation.
  - **Pre-Evaluation Abandonment:** Learners may explicitly transition an unevaluated terminal attempt in `OPEN` (`awaiting_evaluation`) directly to `ABANDONED`.
  - **Atomic Consolidation Idempotency:** Commits `CONSOLIDATED` in one `BEGIN IMMEDIATE` transaction after verifying relational `(Q, R, attempt_id, evaluation)` links, enforcing idempotency via `UNIQUE(attempt_id)` (returning `ALREADY_CONSOLIDATED` on duplicate calls).

### 6.2 Workspace Resolution, Host Provisioning, Error Taxonomy & Verified Backups
- **Workspace Resolution & Host Provisioning:** Workspaces are resolved strictly via the nearest-ancestor `.learning-workspace` marker file (`workspace_id`); `.git` directories are never used as an implicit workspace fallback. One-time **host provisioning** (creating the dedicated OS service user, initializing the `0600` SQLite DB via `lmsd-admin provision`, and installing the hardened systemd units from `packaging/systemd/` — `User=lmsd`, `SocketGroup=live-quiz`, `SocketMode=0660`, `/run/live-quiz/lmsd.sock`, `/var/lib/live-quiz/lms.sqlite3`, `--http-port 8765`, `--idle-timeout-s 300`, daily backup timer with `--keep 14`) is separate from `learningctl init`. Same-dir `learningctl init` is idempotent for validly registered markers; unknown markers fail closed (`UNREGISTERED_WORKSPACE_MARKER`).
- **Fail-Closed DB Taxonomy:** DB/daemon failures classify deterministically into `NOT_PROVISIONED`, `MISSING_OR_LOCKED` (including unsearchable `000` dirs and read-only WAL dirs lacking sidecars), `CORRUPT` (including a `user_version = 1` DB missing any required table from `SCHEMA_V1_TABLES`, with no silent auto-repair in `provision_db()`), `MIGRATION_REQUIRED`, and `UNSUPPORTED_SCHEMA`. Schema migrations are explicit `lmsd-admin migrate` commands gated on a pre-migration verified backup (`--backup-dir`). Missing DB/backup directories are created privately at `0700` and DB/sidecar files enforced at `0600`.
- **Verified Online Backups, Retention & Atomic Restore:** Backups are triggered before migrations and via `packaging/systemd/lmsd-backup.timer` (`OnCalendar=daily`, `RandomizedDelaySec=15m`, `lmsd-admin backup --keep 14`), executed off the `asyncio` event loop via `conn.backup()` to a temp file **on the same filesystem** → `PRAGMA quick_check` → switch staged copy to `PRAGMA journal_mode = DELETE` (self-contained single-file artifact) → `fsync` file → atomic `os.replace()` → unlink stale `-wal`/`-shm` destination sidecars → `fsync` parent directory (never overwriting the last verified backup on failure). `prune_backups()` retains the newest `N` matching backup files while excluding the live `db_path`. Verified atomic recovery (`lmsd-admin restore` / `restore_db()`) runs health preflight on the candidate backup, stages via `conn.backup()` on the destination filesystem, verifies `PRAGMA quick_check`, switches to `journal_mode = DELETE`, optionally captures a pre-restore safety backup (failing closed with `MISSING_OR_LOCKED` if the live DB is locked, or preserving a raw corrupt-DB forensic copy including `-wal`/`-shm` at `0600` if the live DB is corrupt), `fsync`s, atomically promotes via `os.replace()`, unlinks stale WAL sidecars, and `fsync`s the parent directory. Off-host backup sync, if added later, encrypts backup files externally (`age`/`restic`).

---

## 7. Pedagogical Scoping & Three-Stage Socratic Debrief

- **Scoping Gate:** Assessment readiness is evaluated contextually when `tutor` compiles a candidate Assessment Brief approved by the learner; prior exposure informs difficulty calibration but is never equated to mastery ([ADR-0009](./decisions/0009-modular-portable-reference-skills.md)).
- **Three-Stage Socratic Debrief:** (1) Results Overview (high-level attainment without revealing answers) → (2) Guided Socratic Reflection (diagnostic probes exploring misconceptions) → (3) Consolidation (canonical explanations, future practice priorities, atomic `CONSOLIDATED` commit).
- **Bounded Debrief Guideline:** 1 consolidated report + ~1–3 follow-up turns is a pedagogical facilitation guideline, not a hard technical limit. Interrupted debriefs save structured checkpoints rather than chat transcripts.
- **Selective Documentation:** No mandatory external note vault; durable engineering notes belong selectively in the active project repository.

---

## 8. Explicitly Deferred Implementation Boundaries

The following implementation details remain intentionally deferred *(note: `DEF-02` is intentionally reserved/retired to preserve stable IDs across planning records)*:
- **`DEF-01` *(Contract & Schemas Implemented)*:** Pydantic v2 models (`src/live_quiz/schemas/contracts.py`, `export.py`) and exported JSON Schemas (`schemas/*.schema.json`) with recursive `extra="forbid"` / `strict=True` negative nesting tests are implemented on `main`.
- **`DEF-03` *(HTTP/Cookie Contract Implemented; Idle Timeout Deferred)*:** Single-use 256-bit `GET /session/bootstrap?token=...` redemption to `HttpOnly; SameSite=Strict; Path=/` cookie (`lms_session`), strict `Host`/`Origin`/`Sec-Fetch-Site`/CSP middleware, streaming `413` body cap, and HTTP error status codes (`400`/`403`/`404`/`409`/`413`/`422`/`503`) are implemented in `src/live_quiz/http/app.py` ([PR #16](https://github.com/kiskaadee/live-quiz/pull/16)). Optional session idle/disconnect pause-timeout mechanics remain deferred.
- **`DEF-04` *(Implemented)*:** `.learning-workspace` metadata, `learningctl` subcommand/flag grammar, global CLI JSON format version, JSON schemas (`schemas/cli/*.schema.json`), runtime CLI commands, and [`docs/learningctl.md`](./learningctl.md) are implemented on `main`.
- **`DEF-05` *(Implemented; Optional Automated Off-Host Sync Deferred)*:** Private UDS IPC wire framing (`ipc_version: 1`, 4-byte big-endian length prefix, 16 MiB cap in `src/live_quiz/ipc/protocol.py`), out-of-band `lmsd-admin` (`provision`/`health`/`migrate`/`backup`/`restore`) and verified atomic `restore_db()` ([PR #21](https://github.com/kiskaadee/live-quiz/pull/21)), `prune_backups()`/`--keep`, systemd `LISTEN_FDS=1` socket adoption, `--idle-timeout-s` active-session guard, and hardened `packaging/systemd/lmsd.{socket,service}` + `lmsd-backup.{service,timer}` templates ([PR #22](https://github.com/kiskaadee/live-quiz/pull/22)), and the wheel build smoke suite (`tests/test_packaging_wheel.py`) and Linux/NixOS host deployment & operator runbook (`packaging/README.md`, [PR #23](https://github.com/kiskaadee/live-quiz/pull/23)) are implemented on `main`. Only optional automated off-host encrypted backup sync wiring (`age`/`restic` manual recipes are documented in `packaging/README.md`) remains deferred.
- **`I9-01` (Issue #9 — Separate Milestone):** Companion skill portability details, single-agent execution fallbacks, skill-facing CLI usage conventions, and optional Tutor UX guidance.

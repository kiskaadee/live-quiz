# Unified Local LMS & Interactive Assessment Architecture Specification

**Repository:** `live-quiz` (`/home/kiskaadee/Projects/active/live-quiz`)  
**Products:** Unified Local LMS (`lmsd` daemon + `learningctl` CLI + bundled SPA + offline `validate`) & Reference Skills Collection (`skills/`)  
**Status:** Reconciled Architectural Baseline (Stage 2 + Wave 1 EGM Resolution — `ADR-0003`–`0005`, `ADR-0008`–`0012`)

---

## 1. Problem Definition & Core Intent

Conversational AI tutoring in chat interfaces lacks a stable, invariant assessment contract. During freeform dialogues, each response mutates conversational context, leading to prompt drift, non-deterministic difficulty adjustments, and conversational generosity. Tutors cannot reliably measure performance against an uncompromised standard because the measurement instrument shifts in response to learner struggle.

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
        DB[("Single Stdlib SQLite DB (WAL, 0600, FKs ON)\n• Global Competencies/Objectives + Immutable (Q, R)\n• Active/Paused Attempts (max 1 ACTIVE)\n• Pre-Consolidation Payloads (OPEN / ABANDONED)\n• Canonical CONSOLIDATED Ledger")]
        HTTP["Static Token-Gated Loopback HTTP\n(127.0.0.1 / ::1, F-09 Token, CSP,\nPublic Q DTOs Only)"]
        BKP["Verified SQLite Online Backups\n(systemd .timer / pre-migration, quick_check)"]
    end

    SPA["Learner Browser SPA (Vite Plus / KaTeX / Mermaid / CodeMirror)"]

    QD -->|"Schema check"| VAL
    LO & QD & TU & EV -->|"Narrow CLI only"| CTL
    CTL --> IPC
    IPC --> DB
    DB --- BKP
    DB -->|"Active Session Public Q DTOs"| HTTP
    HTTP <-->|"Answers & Submit"| SPA
```

---

## 2. System Responsibilities & Boundaries

Per [ADR-0008](./decisions/0008-two-product-repository-architecture.md) and [ADR-0010](./decisions/0010-unified-local-lms-service.md), the repository distributes two decoupled products:

1. **The Unified Local LMS (`lmsd` + `learningctl` + bundled SPA + offline `validate`):** An AI-agnostic local assessment engine and SQLite learning registry running on Linux. It owns the global competency/objective catalog, immutable `(Q, R)` definitions, workspace provenance, active quiz sessions, server-authoritative monotonic timing, pre-consolidation records, canonical mastery consolidation, and verified SQLite online backups.
2. **The Reference Skills Collection (`skills/`):** Four portable markdown agent skills (`learning-objectives`, `quiz-designer`, `quiz-evaluator`, `tutor`) that interact with `lmsd` strictly through the black-box `learningctl` CLI ([ADR-0009](./decisions/0009-modular-portable-reference-skills.md)).

### Component Boundaries

| Component | Responsibility | Inputs | Outputs | Core Invariants |
| :--- | :--- | :--- | :--- | :--- |
| **`lmsd` (Unified LMS Daemon)** | Runs under dedicated OS service user (`0600` DB); owns stdlib `sqlite3` DB, UDS IPC, static token-gated loopback HTTP, and off-loop verified backups. | UDS IPC from `learningctl`; loopback HTTP from SPA | Public Q DTOs; ACID DB transactions; verified SQLite backups | Strict route/DTO blind-pass isolation (`ADR-0004`); UDS rubric state gate (`D-4`); `F-09` + CSP (`ADR-0005`); max 1 `ACTIVE` session (`D-5`); no idle-exit while `ACTIVE` (`D-7`). |
| **`learningctl` (Agent-Facing CLI)** | Narrow domain CLI over UDS IPC (`--json` with single global CLI format version). | Agent/user commands, `.learning-workspace` | Structured JSON (`status`, session launch URL, `(R, attempt)` for terminal `attempt_id`, consolidation status) | Black-box contract (`learningctl.md`/`--help`); excludes host provisioning, DB migration, and backup restore (`S1-14`); `status --all` succeeds outside a workspace (`D-7`). |
| **Offline `validate`** | Standalone authoring/CI validator running Pydantic `strict=True` + `extra="forbid"` checks without touching `lmsd` or DB. | `questionnaire.json`, `rubric.json` | Validation result (and optional stdlib audit fingerprint) | Single validation mode (`Z-1`); no daemon or DB required (`CD-02`). |
| **`learning-objectives`** | Formulates observable, assessable competencies; queries global catalog via `learningctl` to propose new objectives and M:N links. | Topic / Goals / Context, global catalog | Proposed objectives & evidence criteria | Canonical identity established by `lmsd`; separates intention from demonstration. |
| **`quiz-designer`** | Compiles an approved Assessment Brief into coordinated `(Q, R)` contracts; uses offline `validate` and registers atomically via `learningctl`. | Assessment Brief, learner history | Registered `AVAILABLE` `(Q, R)` pair | Max 3-question chains; independent rubrics; explicit behavioral authoring (`S1-03`); `objectives` (`min_length=1`). |
| **`quiz-evaluator`** | Context-isolated post-hoc evaluation of a terminal attempt against its frozen rubric. | `(R, attempt)` retrieved via `learningctl` for a terminal `attempt_id` | `evaluation` bound to `attempt_id`, submitted via `learningctl` | Fresh context (zero chat history); zero SHA-256 hex verification (`Z-2`); evaluates `DRAFT` evidence without penalty. |
| **`tutor`** | Facilitates learning, runs read-only `learningctl status` once at init, obtains learner consent, leads bounded Socratic debrief, commits consolidation. | Learner dialogue, `learningctl status` & history | Consolidated learning interaction & observations | Zero crypto in `tutor`; explicit learner consent before registration or reassessment (`BL-01`). |

---

## 3. Immutable Assessment Pairs, Contract Versioning & Relational Integrity

Per [ADR-0011](./decisions/0011-immutable-assessments-versioning-and-jcs.md), assessments follow four core contracts and relational/versioning invariants:

### 3.1 Four Versioned Contracts
1. **`questionnaire.json` (Public Presentation Contract):** Contains integer `schema_version` (starting at `1`), explicit `objectives` (`min_length=1`), timing policy, question IDs, markdown prompts, Mermaid diagrams, KaTeX equations, interaction primitives, options, and code stubs. Enforces recursive `extra="forbid"` and `strict=True` across all nested Pydantic models (`ADR-0004`, `Z-2`).
2. **`rubric.json` (Private Evaluation Contract):** Contains expected answers, observable criteria (Complete / Partial / Insufficient), failure modes, misconception signatures, and deterministic mappings to canonical `learning_objective_id`s. Stored inside `lmsd`'s SQLite DB and supplied only to `quiz-evaluator` via `learningctl` for a specific terminal `attempt_id` when no `ACTIVE`/`PAUSED` attempt exists for that `assessment_id` (`D-4`).
3. **Attempt Record (Durable Execution Evidence):** Persisted inside `lmsd`'s unified DB ([ADR-0012](./decisions/0012-unified-encrypted-persistence-and-lifecycle.md)). Records `attempt_id`, `assessment_id`, `schema_version` provenance (`DEF-01`), `workspace_id`, terminal status (`COMPLETED`, `CLOSED_EARLY`, `TIMED_OUT`), active/wall-clock durations, and responses preserving question-to-objective references verbatim. Every response records its state via the **Response State Triad**:
   - `SUBMITTED`: Explicitly confirmed by the learner (including explicit blank submissions).
   - `DRAFT`: Latest acknowledged autosave payload preserved at termination (represents acknowledged learner input; untouched empty fields remain `UNANSWERED`).
   - `UNANSWERED`: Zero acknowledged learner input recorded (payload is `null`).
   - *Lifecycle Constraints (`D-1`):* `COMPLETED` requires explicit final submission with every item in `SUBMITTED` state. `CLOSED_EARLY` and `TIMED_OUT` decouple termination from per-item states and may commit with any combination of `SUBMITTED`, `DRAFT`, and `UNANSWERED` items (including all-`SUBMITTED` if time expires while reviewing). Once a terminal state commits under `BEGIN IMMEDIATE`, it is strictly immutable and absorbing.
4. **`evaluation` Record (Diagnostic Assessment Report):** Submitted by `quiz-evaluator` via `learningctl`, explicitly bound to `attempt_id` with `1:1` uniqueness (`D-3`). Contains criterion-level attainment correlated deterministically to canonical objective references, failure-mode classifications (`CONCEPTUAL`, `LOGICAL`, `SYNTACTIC`, `OMISSION`, `REGRESSION`), misconception hypotheses, and debrief probes.
   - *Response State Triad Rules:* Explicit blank `SUBMITTED` is graded as an intentional empty response; `DRAFT` is evaluated as available learning evidence without automatic penalty (disclosing draft provenance and never speculating on unwritten thoughts); `UNANSWERED` reports absence of evidence without inferring misconception.

### 3.2 Flat Identity, Atomic Registration & Relational Integrity
- **No `assessment_version` or Lineage (`BL-01`, `BL-02`, `S1-08`):** Modifying either $Q$ or $R$ requires registering a fresh pair under a new flat `assessment_id`. `assessment_version` is omitted from day one and rejected fail-closed (`extra="forbid"`). Competencies and objectives live in a global catalog; longitudinal mastery is tracked exclusively via M:N `learning_objective_id` links (`D-7`).
- **Single-Transaction Atomic Registration (`Z-1`):** `learningctl register Q R` executes in one `BEGIN IMMEDIATE` transaction inside `lmsd`, validating $(Q, R)$ strictly, allocating `assessment_id`, and committing `AVAILABLE` atomically (rolling back cleanly on any failure).
- **Relational 4-Way Integrity (`Z-2`, `D-3`):** `PRAGMA foreign_keys = ON`, immutable rows, and `1:1` `attempt_id` evaluation uniqueness enforce 4-way $(Q, R, \text{attempt}, \text{evaluation})$ correspondence natively in SQLite. Optional audit fingerprints on $Q$ use stdlib `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)` + `SHA-256`.
- **Simple Fail-Closed Versioning (`Z-5(a)`, `S1-03`, `S1-05`):** `questionnaire.json` uses integer `schema_version: 1`, failing closed (`UNSUPPORTED_SCHEMA_VERSION`) on unknown versions. All assessment-significant configuration must be explicitly authored; in-place pair rewrites and `clone-upgrade` commands are prohibited.

---

## 4. Assessment Administration, Security & Timing Model

### 4.1 Composable Interaction Primitives & Chaining
- Four canonical primitives rendered by the offline Vite Plus (`vp`) SPA ([ADR-0005](./decisions/0005-python-fastapi-vite-stack.md)): `select` (radio/checkbox), `text` (single/multi-line markdown), `code` (static CodeMirror/Monaco editor with **zero runtime code execution**, [ADR-0003](./decisions/0003-static-code-challenges.md)), and `mapping` (ordering/association).
- Maximum **3 questions per chain**; shared stimulus allowed, with independent rubrics and sufficient canonical context to prevent compound penalization.

### 4.2 Blind Pass, Route/DTO Isolation, UDS State Gate & `F-09` Hardening
- **Blind Pass ([ADR-0004](./decisions/0004-questionnaire-rubric-separation.md)):** Zero immediate correctness feedback or hints during administration.
- **Route/DTO Isolation (`CD-01`):** Quiz HTTP handlers inside `lmsd` serialize strictly the single active session's public questionnaire DTOs and accept response mutations, with zero access to `rubric.json`, grading logic, or unrelated workspaces/assessments.
- **UDS Rubric State Gate (`D-4`):** Rubric retrieval via `learningctl` is scoped strictly to a specific terminal `attempt_id` and fails closed if any `ACTIVE` or `PAUSED` attempt exists for that `assessment_id`.
- **Static Token-Gated Loopback HTTP & Browser Hardening (`F-09`, `D-5`, `D-7`, `Z-5(d)`):** `lmsd` runs a static loopback listener (`127.0.0.1` / `::1`) rejecting unauthenticated requests when no session is active; enforces **at most one `ACTIVE` session daemon-wide**; validates `Host`/`Origin` headers; requires an unguessable per-session capability token (single-use bootstrap redemption, `Referrer-Policy: no-referrer`, invalidated immediately on pause/termination); and enforces strict CSP (`default-src 'self'`, no `unsafe-inline` scripts, `connect-src 'self'`), sanitized Markdown HTML, and Mermaid `securityLevel: 'strict'`.
- **Lazy Server-Authoritative Monotonic Timing & Crash Recovery (`ADR-0005`, `D-2`, `Z-5(c)`):** Active time accumulates via `CLOCK_MONOTONIC` (`accumulated_active_ns` against immutable `time_limit_ns`, halting during OS suspend) with bounded periodic checkpoints while `ACTIVE`. No background `asyncio` watchdog is needed: every session read, autosave, submit, or `learningctl status` call evaluates the deadline lazily inside `BEGIN IMMEDIATE` after acquiring the write lock. On `lmsd` startup after crash or reboot, any attempt found `ACTIVE` from a prior process/boot atomically transitions to `PAUSED` at its last committed `accumulated_active_ns`. The browser SPA pauses visual ticks when hidden and resyncs via Page Visibility on return.

---

## 5. Unified SQLite Persistence, Lifecycle & Verified Backups

Per [ADR-0012](./decisions/0012-unified-encrypted-persistence-and-lifecycle.md), `lmsd` owns **one OS-wide stdlib `sqlite3` database** (WAL mode, `PRAGMA foreign_keys = ON`, `0600` dedicated OS service-user permissions) with strict logical table separation:

1. **Global Catalog & Immutable Definitions:** Global competencies/objectives, workspaces (`.learning-workspace`, rejecting Git root), and immutable registered `(Q, R)` pairs (`AVAILABLE`).
2. **Active & Paused Sessions:** In-progress answers, monotonic timing checkpoints, and direct foreign-key reference to `assessment_id`.
3. **Pre-Consolidation Payloads:** Terminal attempts, `1:1` `attempt_id`-bound evaluations, and lightweight structured debrief checkpoints (never full chat transcripts). Retained across `ABANDONED` without auto-revival.
4. **Canonical Consolidated Ledger:** Finalized `CONSOLIDATED` mastery records and contextual observations. Mastery queries read exclusively from `CONSOLIDATED` tables.

### 5.1 3-State Interaction Lifecycle & Relational Consolidation (`Z-5(b)`, `D-3`, `D-6`, `D-7`)
- **Three Persisted Dispositions:** `OPEN` (with nullable `deferred_at` timestamp for learner-deferred debriefs), `CONSOLIDATED`, and `ABANDONED` (reversible on explicit learner request; hidden from default `status` and `--all`, discoverable via an opt-in listing mode in `DEF-04`).
- **Derived Read-Only Sub-Phases:** For `OPEN` interactions, `learningctl status` derives `awaiting_evaluation` (terminal attempt present, `evaluation` row absent) vs. `awaiting_debrief` (both present) purely from DB state with zero mutation.
- **Pre-Evaluation Abandonment (`D-6`):** Learners may explicitly transition an unevaluated terminal attempt in `OPEN` (`awaiting_evaluation`) directly to `ABANDONED`.
- **Atomic Consolidation Idempotency (`Z-5(b)`):** Commits `CONSOLIDATED` in one `BEGIN IMMEDIATE` transaction after verifying relational `(Q, R, attempt_id, evaluation)` links, enforcing idempotency via `UNIQUE(attempt_id)` (returning `ALREADY_CONSOLIDATED` on duplicate calls).

### 5.2 Fail-Closed Taxonomy & Simple Verified SQLite Online Backups (`S1-10`, `Z-3`, `Z-4`, `D-7`)
- **Workspace & DB Errors (`S1-10`):** Same-dir `learningctl init` is idempotent for validly registered markers; unknown markers fail closed (`UNREGISTERED_WORKSPACE_MARKER`). DB/daemon failures classify deterministically into `NOT_PROVISIONED`, `MISSING_OR_LOCKED`, `CORRUPT`, `MIGRATION_REQUIRED`, and `UNSUPPORTED_SCHEMA`. Schema migrations are explicit admin commands gated on a pre-migration verified backup.
- **Verified Online Backups (`Z-4`, `D-7`):** Triggered before migrations and via an external systemd `.timer`, executed off the `asyncio` event loop via `conn.backup()` to a temp file **on the same filesystem** → `PRAGMA quick_check` → `fsync` file → atomic `os.replace()` → `fsync` parent directory (never overwriting the last verified backup on failure). Off-host backup sync, if added later, encrypts backup files externally (`age`/`restic`).

---

## 6. Pedagogical Scoping & Three-Stage Socratic Debrief

- **Scoping Gate:** Assessment readiness is evaluated contextually when `tutor` compiles a candidate **Assessment Brief** approved by the learner; prior exposure informs difficulty calibration but is never equated to mastery (`ADR-0009`).
- **Three-Stage Socratic Debrief:** (1) Results Overview (high-level attainment without revealing answers) $\to$ (2) Guided Socratic Reflection (diagnostic probes exploring misconceptions) $\to$ (3) Consolidation (canonical explanations, future practice priorities, atomic `CONSOLIDATED` commit).
- **Bounded Debrief Guideline (`BL-09`):** 1 consolidated report + ~1–3 follow-up turns is a pedagogical facilitation guideline, not a hard technical limit. Interrupted debriefs save lightweight structured checkpoints, never chat transcripts.
- **Selective Documentation:** No mandatory centralized vault (`~/Brain/00-inbox/`); durable engineering notes belong selectively in the active project repository.

---

## 7. Explicitly Deferred Implementation Boundaries

The following engineering specifications remain intentionally unresolved until post-Stage-3 implementation (`S3-01`):
- **`DEF-01`:** Exact field names and `.schema.json` specs (`questionnaire.json`, `rubric.json`, attempt payload incl. `schema_version` provenance, `evaluation.json`) and recursive `extra="forbid"` / `strict=True` negative nesting tests. *(Note: former `DEF-02` RFC 8785 JCS library & raw-byte conformance suite is retired by `Z-2`.)*
- **`DEF-03`:** Exact `F-09` capability-token transport, entropy, HTTP error status codes, optional session idle/disconnect pause-timeout mechanics, and offline `validate` CLI flags/output schema.
- **`DEF-04`:** Exact `.learning-workspace` metadata, `learningctl` subcommand/flag spellings, global CLI JSON format version, JSON schemas (`status`, `deferred_at`, derived `awaiting_evaluation`/`awaiting_debrief`, opt-in `ABANDONED` listing, structured debrief checkpoint, optional read-only export), and `learningctl.md`.
- **`DEF-05`:** Exact `lmsd` systemd `.socket`/`.service`/`.timer` units, UDS path/group/modes, private IPC wire framing, XDG paths, admin migrate/restore tooling, backup retention count, and optional external off-host backup encryption/sync (`age`/`restic`).
- **`I9-01` (Issue #9 — Separate Milestone):** Companion skill portability details, single-agent execution fallbacks, `learningctl.md` operating contract, and optional Tutor UX guidance.

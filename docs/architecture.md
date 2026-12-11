# Unified Local LMS & Interactive Assessment Architecture Specification

**Repository:** `live-quiz` (`/home/kiskaadee/Projects/active/live-quiz`)  
**Products:** Unified Local LMS (`lmsd` daemon + `learningctl` CLI + bundled SPA + offline `validate`) & Reference Skills Collection (`skills/`)  
**Status:** Reconciled Architectural Baseline (Stage 2 — `ADR-0003`–`0005`, `ADR-0008`–`0012`)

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

    VAL["Offline validate (Draft / Registered-Pair + JCS Hq)"]
    CTL["learningctl CLI (Black-Box, --json <major>.<minor>)"]

    subgraph LMS["Unified Local LMS Daemon (lmsd — Dedicated OS Service User)"]
        IPC["Private Typed UDS IPC"]
        DB[("Single Encrypted SQLite DB (WAL)\n• Immutable (Q, R) + Hq\n• Active/Paused Attempts\n• Pre-Consolidation Payloads\n• Canonical CONSOLIDATED Ledger")]
        HTTP["Session-Scoped Loopback HTTP\n(127.0.0.1 / ::1, F-09 Token,\nPublic Q DTOs Only)"]
        BKP["5-Step Verified Encrypted\nOnline Backups (Out-of-Band Key)"]
    end

    SPA["Learner Browser SPA (Vite Plus / KaTeX / Mermaid / CodeMirror)"]

    QD -->|"Draft / Pair check"| VAL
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

1. **The Unified Local LMS (`lmsd` + `learningctl` + bundled SPA + offline `validate`):** An AI-agnostic local assessment engine and encrypted learning registry running on Linux. It owns immutable `(Q, R)` definitions, workspace provenance, active quiz sessions, monotonic timing, pre-consolidation records, canonical mastery consolidation, and verified encrypted backups.
2. **The Reference Skills Collection (`skills/`):** Four portable markdown agent skills (`learning-objectives`, `quiz-designer`, `quiz-evaluator`, `tutor`) that interact with `lmsd` strictly through the black-box `learningctl` CLI ([ADR-0009](./decisions/0009-modular-portable-reference-skills.md)).

### Component Boundaries

| Component | Responsibility | Inputs | Outputs | Core Invariants |
| :--- | :--- | :--- | :--- | :--- |
| **`lmsd` (Unified LMS Daemon)** | Runs under dedicated OS service user; owns encrypted SQLite DB, UDS IPC, session-scoped loopback HTTP, and verified Online Backups. | UDS IPC from `learningctl`; loopback HTTP from SPA | Public Q DTOs; DB transactions; verified encrypted backups | Strict route/DTO blind-pass isolation (`ADR-0004`); `F-09` loopback/origin/token gating (`ADR-0010`); zero LLM at runtime; serialized writes (`BEGIN IMMEDIATE`). |
| **`learningctl` (Agent-Facing CLI)** | Narrow domain CLI over UDS IPC (`--json` with per-command `"<major>.<minor>"` `schema_version`). | Agent/user commands, `.learning-workspace` | Structured JSON (`status`, session launch URL, `(R, attempt)` for evaluator, consolidation receipt) | Black-box contract (`learningctl.md`/`--help`); excludes host provisioning, key escrow, DB migration, and backup restore (`S1-14`). |
| **Offline `validate`** | Standalone authoring/CI validator running Layer 1 `B2.2` strict parsing, schema checks, and RFC 8785 JCS $H_q$ calculation without touching `lmsd` or DB. | Draft or registered `questionnaire.json` / `rubric.json` | Validation result & $H_q$ digest | Clearly distinguishes pre-registration draft validation from registered-pair validation (`CD-02`). |
| **`learning-objectives`** | Formulates observable, assessable competencies; queries catalog via `learningctl` to propose new objectives and M:N links. | Topic / Goals / Context, catalog via `learningctl` | Proposed objectives & evidence criteria | Canonical identity established by `lmsd`; separates intention from demonstration. |
| **`quiz-designer`** | Compiles an approved Assessment Brief into coordinated `(Q, R)` contracts; uses offline `validate` and registers via `learningctl`. | Assessment Brief, learner history | Registered `AVAILABLE` `(Q, R)` pair | Max 3-question chains; independent rubrics; explicit behavioral authoring (`S1-03`); `objectives` (`min_length=1`). |
| **`quiz-evaluator`** | Context-isolated post-hoc evaluation of submitted attempt against frozen rubric. | `(R, attempt)` retrieved via `learningctl` | `evaluation` submitted via `learningctl` | Fresh context (zero chat history); verifies `assessment_id` & $H_q$ correspondence (`S1-06`); evaluates `DRAFT` evidence without penalty. |
| **`tutor`** | Facilitates learning, runs read-only `learningctl status` once at init, obtains learner consent, leads bounded Socratic debrief, commits consolidation. | Learner dialogue, `learningctl status` & history | Consolidated learning interaction & observations | Zero crypto in `tutor` (`S1-06`); cannot auto-finalize/auto-abort `REGISTERING` (`S1-11`); pre-flight `AVAILABLE` + runtime support (`S1-04`). |

---

## 3. Immutable Assessment Pairs, Contract Versioning & JCS Integrity

Per [ADR-0011](./decisions/0011-immutable-assessments-versioning-and-jcs.md), assessments follow four core contracts and cryptographic/versioning invariants:

### 3.1 Four Versioned Contracts
1. **`questionnaire.json` (Public Presentation Contract):** Contains `schema_version`, `assessment_id` (required for all registered/executable assessments; omitted only in pre-registration offline draft `validate`), explicit `objectives` (`min_length=1` for executable assessments), timing policy, question IDs, markdown prompts, Mermaid diagrams, KaTeX equations, interaction primitives, options, and code stubs. Enforces recursive `extra="forbid"` and `strict=True` across all nested models (`ADR-0004`, `B2.1`).
2. **`rubric.json` (Private Evaluation Contract):** Embeds `assessment_id` and `expected_questionnaire_hash` ($H_q$). Contains observable criteria (Complete / Partial / Insufficient), failure modes, misconception signatures, and deterministic mappings to canonical `learning_objective_id`s. Stored inside `lmsd`'s encrypted DB and supplied only to `quiz-evaluator` via `learningctl` after attempt submission.
3. **Attempt Record (Durable Execution Evidence):** Persisted inside `lmsd`'s unified DB ([ADR-0012](./decisions/0012-unified-encrypted-persistence-and-lifecycle.md)). Records `attempt_id`, `assessment_id`, `questionnaire_hash` ($H_q$), contract-version provenance (`DEF-01`), `workspace_id`, terminal status (`COMPLETED`, `CLOSED_EARLY`, `TIMED_OUT`), active/wall-clock durations, and responses preserving question-to-objective references verbatim. Every response records its state via the **Response State Triad**:
   - `SUBMITTED`: Explicitly confirmed by the learner (including explicit blank submissions).
   - `DRAFT`: Latest acknowledged autosave payload preserved at termination (represents acknowledged learner input; untouched empty fields remain `UNANSWERED`).
   - `UNANSWERED`: Zero acknowledged learner input recorded (payload is `null`).
   - *Lifecycle Constraints:* `COMPLETED` requires every item to be `SUBMITTED`; `CLOSED_EARLY` and `TIMED_OUT` require at least one item to be `DRAFT` or `UNANSWERED`. Once a terminal state commits under `BEGIN IMMEDIATE`, it is strictly immutable and absorbing.
4. **`evaluation` Record (Diagnostic Assessment Report):** Submitted by `quiz-evaluator` via `learningctl`. Contains criterion-level attainment correlated deterministically to canonical objective references, failure-mode classifications (`CONCEPTUAL`, `LOGICAL`, `SYNTACTIC`, `OMISSION`, `REGRESSION`), misconception hypotheses, and debrief probes.
   - *Response State Triad Rules:* Explicit blank `SUBMITTED` is graded as an intentional empty response; `DRAFT` is evaluated as available learning evidence without automatic penalty (disclosing draft provenance and never speculating on unwritten thoughts); `UNANSWERED` reports absence of evidence without inferring misconception.

### 3.2 Flat Identity, Registration Lifecycle & 3-Layer JCS Hashing
- **No `assessment_version` or Lineage (`BL-01`, `BL-02`, `S1-08`):** Modifying either $Q$ or $R$ requires registering a fresh pair under a new flat `assessment_id`. `assessment_version` is omitted from day one and rejected fail-closed (`extra="forbid"`). Longitudinal mastery is tracked exclusively via M:N `learning_objective_id` links.
- **Two-Phase Registration (`BL-07`, `S1-11`):** `REGISTERING` $\to$ `AVAILABLE` / `ABORTED`. `assessment_id` is allocated in `REGISTERING` before final $H_q$ calculation and is never reused. Incomplete `REGISTERING` entries have no TTL expiry and appear under `incomplete_registrations` in `learningctl status`. `ABORTED` purges unverified draft payloads while retaining permanent `assessment_id` reservation and admin audit metadata (hidden from learner `status`/`--all`).
- **3-Layer RFC 8785 JCS Pipeline (`B2.1`–`B2.3`, `S1-06`, `S1-07`):**
  1. **Layer 1 (`B2.2` strict parser, scoped to `questionnaire.json`):** Valid UTF-8 without BOM; reject unpaired surrogates and Unicode noncharacters; no Unicode normalization (preserve exact code points); reject duplicate keys after unescaping; reject `NaN`/`Infinity`/`-Infinity`; reject float/exponent lexical tokens (`600.0`, `1e0`, `1e400`) and enforce integers in $[-(2^{53}-1), +(2^{53}-1)]$. (Integer-only restriction does not apply to attempt/evaluation payloads.)
  2. **Layer 2 (Full RFC 8785 JCS):** Established RFC 8785 library operating on the raw Layer 1 JSON tree (never Pydantic's `model_dump()`). Canonical UTF-8 bytes are persisted alongside $H_q$ in `lmsd`.
  3. **Layer 3 (`SHA-256`):** Lowercase hex digest $H_q$. Verified by a mandatory raw-byte CI conformance suite (`DEF-02`).

### 3.3 Unified 4-Pillar Contract Versioning (`S1-01`–`S1-05`)
- `questionnaire.json`'s top-level `schema_version` (covered by $H_q$) governs (1) structure/validation, (2) frozen omitted-field semantics, (3) assessment-significant runtime interpretation, and (4) questionnaire-defined response semantics—excluding cosmetic UI and internal refactoring.
- All assessment-significant configuration must be explicitly authored (`S1-03`); omission is allowed only for frozen *"absent / not applicable"* semantics; schemas distinguish absent keys, `null`, and `[]`.
- Normative specs are permanently frozen per `schema_version`. Runtime support retires only at major releases after deprecation notice, failing closed with `UNSUPPORTED_SCHEMA_VERSION`. Historical `AVAILABLE` pairs remain retained ($\text{Runnable}(A) = \text{RegistryAvailable}(A) \land \text{EngineSupports}(A.\text{schema\_version})$), historical evaluations stay independent, and in-place pair rewrites or Registry-side `clone-upgrade` commands are prohibited (`S1-05`).

---

## 4. Assessment Administration, Security & Interaction Model

### 4.1 Composable Interaction Primitives & Chaining
- Four canonical primitives rendered by the offline Vite Plus (`vp`) SPA ([ADR-0005](./decisions/0005-python-fastapi-vite-stack.md)): `select` (radio/checkbox), `text` (single/multi-line markdown), `code` (static CodeMirror/Monaco editor with **zero runtime code execution**, [ADR-0003](./decisions/0003-static-code-challenges.md)), and `mapping` (ordering/association).
- Maximum **3 questions per chain**; shared stimulus allowed, with independent rubrics and sufficient canonical context to prevent compound penalization.

### 4.2 Blind Pass, Route/DTO Isolation & `F-09` Localhost Security
- **Blind Pass ([ADR-0004](./decisions/0004-questionnaire-rubric-separation.md)):** Zero immediate correctness feedback or hints during administration.
- **Route/DTO Isolation (`CD-01`):** Quiz HTTP handlers inside `lmsd` serialize strictly the active session's public questionnaire DTOs and accept response mutations, with zero access to `rubric.json`, grading logic, DB credentials, or unrelated workspaces/assessments.
- **Loopback + `F-09` Gating (`ADR-0010`, `ADR-0005`):** Quiz HTTP binds strictly to loopback (`127.0.0.1` / `::1`), enables/authorizes exposure only for active sessions, validates `Host`/`Origin` headers (preventing DNS rebinding and cross-origin CSRF), and requires an unguessable per-session capability token for session access and all state-mutating calls.
- **Server-Authoritative Monotonic Timing (`ADR-0005`):** Active time accumulates via `CLOCK_MONOTONIC` (`accumulated_active_ns` against immutable `time_limit_ns`) and halts during OS suspend. Every autosave/submit endpoint re-checks the deadline inside `BEGIN IMMEDIATE` after acquiring the write lock so delayed watchdogs can never admit late submissions. The browser SPA pauses visual ticks when hidden and resyncs via Page Visibility on return.

---

## 5. Unified Encrypted Persistence, Lifecycle & Verified Backups

Per [ADR-0012](./decisions/0012-unified-encrypted-persistence-and-lifecycle.md), `lmsd` owns **one OS-wide encrypted SQLite database** (WAL mode; `SQLCipher` candidate) with strict logical table separation:

1. **Immutable Definitions:** Registered `(Q, R)` canonical JCS bytes + $H_q$, `REGISTERING` entries, `ABORTED` tombstones, workspaces (`.learning-workspace`, rejecting Git root), competencies, and objectives.
2. **Active & Paused Sessions:** In-progress answers, monotonic timing checkpoints, and direct foreign-key reference to the immutable `(assessment_id, H_q)` pair in the same DB. Paused attempts whose `schema_version` was later retired are preserved and surfaced in `learningctl status` without silent discard or reinterpretation (`S1-04`).
3. **Pre-Consolidation Payloads:** Submitted attempts, `quiz-evaluator` evaluations, and lightweight structured debrief checkpoints (never full chat transcripts). Retained across `ABANDONED` without auto-revival.
4. **Canonical Consolidated Ledger:** Finalized `CONSOLIDATED` mastery records, append-only lifecycle events, and bundle-bound idempotency receipts. Mastery queries read exclusively from `CONSOLIDATED` tables.

### 5.1 Interaction Lifecycle, Derived `awaiting_evaluation` & Consolidation
- **Five Canonical States (`BL-09`):** `PENDING_DEBRIEF`, `DEFERRED`, `PENDING_CONSOLIDATION`, `CONSOLIDATED`, and `ABANDONED`.
- **Derived Read-Only `awaiting_evaluation`:** Surfaced by `learningctl status` strictly when a submitted attempt exists in the unified DB without a corresponding evaluation record. Never persisted as a 6th state, never a transition target, and causes zero DB mutation or automatic evaluation.
- **Reversible Abandonment:** Separates append-only historical events from current disposition; `ABANDONED` is hidden from default `status` and `--all` and transitions to `DEFERRED` or a new attempt only on explicit learner request.
- **Atomic Bundle-Bound Consolidation (`S1-06`, `S1-17`):** Verifies full 4-way $(Q, R, \text{attempt}, \text{evaluation})$ correspondence and commits `CONSOLIDATED` + an idempotency receipt bound to the complete normalized `(attempt, evaluation, Tutor observations)` bundle in one ACID transaction (identical retries return the existing receipt; mismatched retries fail closed).

### 5.2 Fail-Closed Taxonomy, Key Isolation & 5-Step Verified Backups
- **Workspace & DB Errors (`S1-10`):** Same-dir `learningctl init` is idempotent for validly registered markers; unknown markers fail closed (`UNREGISTERED_WORKSPACE_MARKER`). DB/daemon failures classify deterministically into `NOT_PROVISIONED`, `MISSING_OR_LOCKED`, `CORRUPT`, `MIGRATION_REQUIRED`, and `UNSUPPORTED_SCHEMA`. Schema migrations are explicit out-of-band admin operations gated on a freshly verified backup.
- **Out-of-Band Key Isolation (`S1-15`):** Encryption keys live outside workspaces and backup directories, strictly inaccessible to `learningctl`. Key unavailability is reported as a recoverability failure, never DB corruption.
- **5-Step Verified Online Backups (`S1-15`):** Stage encrypted Online Backup snapshot $\to$ independently reopen with DB engine & key $\to$ run integrity + schema/metadata checks $\to$ atomically promote into verified catalog (discard staging on failure) $\to$ never prune the last verified recovery point. Explicitly separates *artifact integrity*, *cryptographic recoverability*, and *operational recoverability*.

---

## 6. Pedagogical Scoping & Three-Stage Socratic Debrief

- **Scoping Gate:** Assessment readiness is evaluated contextually when `tutor` compiles a candidate **Assessment Brief** approved by the learner; prior exposure informs difficulty calibration but is never equated to mastery (`ADR-0009`).
- **Three-Stage Socratic Debrief:** (1) Results Overview (high-level attainment without revealing answers) $\to$ (2) Guided Socratic Reflection (diagnostic probes exploring misconceptions) $\to$ (3) Consolidation (canonical explanations, future practice priorities, atomic `CONSOLIDATED` commit).
- **Bounded Debrief Guideline (`BL-09`):** 1 consolidated report + ~1–3 follow-up turns is a pedagogical facilitation guideline, not a hard technical limit. Interrupted debriefs save lightweight structured checkpoints, never chat transcripts.
- **Selective Documentation:** No mandatory centralized vault (`~/Brain/00-inbox/`); durable engineering notes belong selectively in the active project repository.

---

## 7. Explicitly Deferred Implementation Boundaries

The following engineering specifications remain intentionally unresolved until post-Stage-3 implementation (`S3-01`):
- **`DEF-01`:** Exact field names and `.schema.json` specs (`questionnaire.json`, `rubric.json`, attempt payload incl. contract-version provenance, `evaluation.json`) and recursive `extra="forbid"` / `strict=True` negative nesting tests.
- **`DEF-02`:** Concrete Python RFC 8785 library selection (`rfc8785` / `jcs` candidates) and raw-byte CI conformance test vectors.
- **`DEF-03`:** Exact `F-09` capability-token transport, entropy, HTTP error status codes, session idle/disconnect pause-timeout mechanics, and offline `validate` CLI flags/output schema.
- **`DEF-04`:** Exact `.learning-workspace` metadata, `learningctl` subcommand/flag spellings, JSON schemas (`status`, `awaiting_evaluation`, retired-version fields, consolidation receipt, structured debrief checkpoint, optional read-only export), and `learningctl.md`.
- **`DEF-05`:** Exact `lmsd` systemd `.socket`/`.service` units, session-scoped HTTP listener lifecycle, UDS path/group/modes, private IPC wire framing, XDG paths, encrypted DB driver (`SQLCipher` candidate), backup integrity-check primitive, credential storage, admin key-escrow/migrate/restore tooling, backup schedule/retention, and external sync target.
- **`I9-01` (Issue #9 — Separate Milestone):** Companion skill portability details, single-agent execution fallbacks, `learningctl.md` operating contract, and optional Tutor UX guidance.

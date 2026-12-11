# ADR-0009: Modular, Portable Reference Skills Collection

- Status: Accepted (Amended 2026-12-11 for Unified Local LMS — `CD-01`–`CD-03`, `BL-01`, `BL-06`–`BL-09`)
- Date: 2026-11-10

## Context
AI-assisted assessment involves multiple pedagogical stages: learning objective formulation, assessment design, session launch, context-isolated evaluation, and Socratic debriefing. If implemented as a single monolithic prompt or tightly coupled to proprietary agent subagent APIs or raw database internals, the workflow cannot be reused across different agent platforms or by learners with different teaching preferences.

## Decision
Provide a modular, portable collection of four reference skills in the repository's `skills/` directory that interact with the unified local LMS exclusively through the black-box `learningctl` CLI (and offline `validate` during authoring):

| Skill | Role | Primary Input | Primary Output |
| :--- | :--- | :--- | :--- |
| **`learning-objectives`** | Formulates observable, assessable competencies; queries the catalog via `learningctl` to propose new objectives and M:N competency links. | Topic / Goals / Context, Registry catalog | Proposed objectives & evidence criteria |
| **`quiz-designer`** | Compiles an approved Assessment Brief into coordinated `(questionnaire.json, rubric.json)` contracts; runs offline `validate` during drafting and registers via `learningctl`. | Assessment Brief, Learner history | Validated, registered `(Q, R)` pair (`AVAILABLE`) |
| **`quiz-evaluator`** | Context-isolated post-hoc evaluation of submitted attempt against rubric; evaluates submitted answers and drafts as learning evidence without automatic penalty; verifies `assessment_id` & $H_q$ correspondence. | `(R, attempt)` retrieved via `learningctl` | `evaluation` submitted via `learningctl` |
| **`tutor`** | Orchestrates learning dialogue, performs initialization snapshot (`learningctl status`), obtains explicit learner consent, launches/resumes quiz sessions via `learningctl`, leads bounded Socratic debrief, and commits atomic consolidation. | Learner interaction, `learningctl status` & history | Consolidated learning interaction & contextual observations |

### Architectural Invariants
1. **Black-Box CLI Boundary (`BL-06`, `S1-14`, `CD-01`):**
   - Skills interact with `lmsd` strictly through the documented `learningctl` CLI (`learningctl.md` / `--help`) and offline `validate`. Skills never access the encrypted SQLite database, key material, UDS socket internals, or privileged admin commands (host provisioning, key escrow, DB migration, backup restore).
2. **Independent Usability & Harness Portability:**
   - Each specialist skill (`learning-objectives`, `quiz-designer`, `quiz-evaluator`) is usable independently without requiring `tutor`; `tutor` composes them.
   - Reference skills are portable markdown instructions (`SKILL.md`) that do not mandate Antigravity-specific subagent APIs (`invoke_subagent`) or hardcode host filesystem paths. Detailed portability fallbacks and `learningctl.md` operating contracts are tracked as separate milestone `I9-01` (Issue #9).
3. **Tutor Authority, Pre-Flight & Consent (`BL-01`, `BL-08`, `S1-04`, `S1-06`, `S1-11`):**
   - **Single Read-Only Initialization Snapshot:** `tutor` runs read-only `learningctl status` (`--json`, `--all`) once at initialization (no polling loops).
   - **Zero Cryptography in Tutor:** `tutor` never computes $H_q$ or performs cryptographic verification; it relies on `lmsd` and `quiz-evaluator` validation results.
   - **Pre-Flight & Explicit Consent:** `tutor` owns pedagogical reassessment decisions, checks `AVAILABLE` status and current runtime `schema_version` compatibility (`S1-04`) before offering reassessment, and requires explicit learner consent before registering a new assessment or starting a reassessment.
   - **No Autonomous `REGISTERING` Mutation:** `tutor` surfaces incomplete `REGISTERING` records from `learningctl status` and offers to resume or abort them, but never auto-finalizes or auto-aborts without explicit authorization (`S1-11`).
4. **Objective Modeling, Learning History & Evidence-First Evaluation:**
   - **M:N Curriculum Graph (`BL-01`, `BL-02`):** Competency $\leftrightarrow$ Objective and Assessment $\leftrightarrow$ Objective relationships are M:N (Competency $\leftrightarrow$ Assessment is derived). Longitudinal mastery is tracked exclusively through shared `learning_objective_id` links (no `assessment_version` lineage).
   - **Exposure vs. Mastery:** Contextual observations (e.g. `INTRODUCED`, `EXPLORED`, `PRACTICED`) are append-only history; exposure informs difficulty calibration but is never equated to mastery.
   - **Evidence-First Evaluation Across Response States:** `quiz-evaluator` evaluates `DRAFT` responses against rubric criteria without penalizing draft status (disclosing draft provenance and never speculating on unwritten thoughts) and reports `UNANSWERED` questions as absence of evidence rather than inferred misconception.
5. **Interaction Lifecycle & Bounded Debrief (`BL-09`, `S1-17`, `CD-03`):**
   - Interactions follow the five canonical states (`PENDING_DEBRIEF`, `DEFERRED`, `PENDING_CONSOLIDATION`, `CONSOLIDATED`, `ABANDONED`) plus derived read-only `awaiting_evaluation` (`ADR-0012`).
   - Bounded debrief (1 consolidated report + ~1–3 follow-up turns) is a **facilitation guideline**, not a hard technical cutoff. Interrupted debriefs persist lightweight structured progress checkpoints via `learningctl`—never full chat transcripts.

## Alternatives Considered
- **Single Monolithic "Mega-Prompt" Skill:** Rejected. Prevents substituting or independently testing individual stages.
- **Retaining a Separate `live-quiz` Wrapper Skill:** Rejected under `CD-01`/`CD-02`. Quiz session launch and resume are now `learningctl` subcommands orchestrated directly by `tutor` or the learner.
- **Hardcoded Antigravity Subagent Hierarchy:** Rejected. Breaks portability across non-Antigravity agent harnesses.

## Consequences
- **Positive:** Clean pedagogical modularity; zero coupling to DB internals or proprietary harnesses; strict separation between context-isolated evaluation and conversational tutoring.
- **Negative / Trade-offs:** Requires maintaining four skill definitions and a clear `learningctl.md` operating contract (`DEF-04`, `I9-01`).

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0008: Two-Product Repository Architecture](./0008-two-product-repository-architecture.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0012: Unified Encrypted SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-encrypted-persistence-and-lifecycle.md)

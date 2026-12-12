# ADR-0009: Modular, Portable Reference Skills Collection

- Status: Accepted (Amended 2026-12-12)
- Date: 2026-11-10

## Context
AI-assisted assessment involves multiple pedagogical stages: learning objective formulation, assessment design, session launch, context-isolated evaluation, and Socratic debriefing. If implemented as a single monolithic prompt or tightly coupled to proprietary agent subagent APIs or raw database internals, the workflow cannot be reused across different agent platforms or by learners with different teaching preferences.

## Decision
Provide a modular, portable collection of four reference skills in the repository's `skills/` directory that interact with the unified local LMS exclusively through the black-box `learningctl` CLI (and offline `validate` during authoring):

| Skill | Role | Primary Input | Primary Output |
| :--- | :--- | :--- | :--- |
| **`learning-objectives`** | Formulates observable, assessable competencies; queries the global catalog via `learningctl` to propose new objectives and M:N competency links (committed via `learningctl` once approved by the learner). | Topic / Goals / Context, Global catalog | Proposed objectives & evidence criteria |
| **`quiz-designer`** | Compiles an approved Assessment Brief (the learner-approved scope summary specifying target objectives, context, and difficulty) into coordinated `(questionnaire.json, rubric.json)` contracts; runs offline `validate` during authoring and registers atomically via `learningctl`. | Assessment Brief, Learner history | Validated, registered `(Q, R)` pair (`AVAILABLE`) |
| **`quiz-evaluator`** | Context-isolated post-hoc evaluation of a terminal attempt against its frozen rubric; evaluates submitted answers and drafts as learning evidence without automatic penalty. | `(R, attempt)` retrieved via `learningctl` for a terminal `attempt_id` | `evaluation` bound to `attempt_id`, submitted via `learningctl` |
| **`tutor`** | Orchestrates learning dialogue, performs initialization snapshot (`learningctl status`), obtains explicit learner consent, launches/resumes quiz sessions via `learningctl`, leads bounded Socratic debrief, and commits atomic consolidation. | Learner interaction, `learningctl status` & history | Consolidated learning interaction & contextual observations |

### Architectural Invariants
1. **Black-Box CLI Boundary:**
   - Skills interact with `lmsd` strictly through the documented `learningctl` CLI (`learningctl.md`, planned CLI contract — see `DEF-04` / `I9-01`, and `--help`) and offline `validate`. Skills never access the SQLite database file directly, UDS socket internals, or privileged admin commands (host provisioning, DB migration, backup restore).
2. **Independent Usability & Harness Portability:**
   - Each specialist skill (`learning-objectives`, `quiz-designer`, `quiz-evaluator`) is usable independently without requiring `tutor`; `tutor` composes them.
   - Reference skills are portable markdown instructions (`SKILL.md`) that do not mandate subagent APIs specific to any one agent harness (such as Antigravity's `invoke_subagent`) or hardcode host filesystem paths. Detailed portability fallbacks and the `learningctl.md` operating contract are tracked as separate milestone `I9-01` (Issue #9).
3. **Tutor Authority, Pre-Flight & Consent:**
   - **Single Read-Only Initialization Snapshot:** `tutor` runs read-only `learningctl status` (`--json`, `--all`) once at initialization (no polling loops). `learningctl status --all` MUST succeed even outside a `.learning-workspace` directory.
   - **Zero Cryptography in Skills:** Neither `tutor` nor `quiz-evaluator` computes or verifies cryptographic hashes; `lmsd` enforces structural and relational integrity via SQLite foreign keys and immutable rows.
   - **Pre-Flight & Explicit Consent:** `tutor` owns pedagogical reassessment decisions, verifies assessment availability before offering reassessment, and requires explicit learner consent before registering a new assessment or starting a reassessment.
4. **Objective Modeling, Learning History & Evidence-First Evaluation:**
   - **Global M:N Curriculum Graph:** Competencies and learning objectives live in a global OS-wide catalog with M:N Competency ↔ Objective and Assessment ↔ Objective relationships (Competency ↔ Assessment is derived), while assessments carry workspace-scoped provenance. Longitudinal mastery is tracked exclusively through shared `learning_objective_id` links (no `assessment_version` lineage).
   - **Exposure vs. Mastery:** Contextual observations (e.g. `INTRODUCED`, `EXPLORED`, `PRACTICED`) are append-only exposure history that `tutor` may record independently of quiz attempts during regular learning dialogues; exposure informs difficulty calibration but is never equated to mastery.
   - **Evidence-First Evaluation Across Response States:** `quiz-evaluator` evaluates `DRAFT` responses against rubric criteria without penalizing draft status (disclosing draft provenance and never speculating on unwritten thoughts) and reports `UNANSWERED` questions as absence of evidence rather than inferred misconception.
5. **Interaction Lifecycle & Bounded Debrief:**
   - Post-attempt interactions follow the three-state disposition (`OPEN`, `CONSOLIDATED`, `ABANDONED`) with a nullable `deferred_at` marker for learner-deferred debriefs and derived sub-phases (`awaiting_evaluation` vs. `awaiting_debrief`; see [ADR-0012](./0012-unified-sqlite-persistence-and-lifecycle.md)).
   - Bounded debrief (1 consolidated report + ~1–3 follow-up turns) is a **facilitation guideline**, not a hard technical cutoff. Interrupted debriefs persist lightweight structured progress checkpoints via `learningctl`—never full chat transcripts.

## Alternatives Considered
- **Single Monolithic "Mega-Prompt" Skill:** Rejected. Prevents substituting or independently testing individual stages.
- **Retaining a Separate `live-quiz` Wrapper Skill:** Rejected. Quiz session launch and resume are `learningctl` subcommands orchestrated directly by `tutor` or the learner.
- **Hardcoded Harness-Specific Subagent Hierarchy:** Rejected. Breaks portability across different AI agent environments.

## Consequences
- **Positive:** Clean pedagogical modularity; zero coupling to DB internals or proprietary harnesses; strict separation between context-isolated evaluation and conversational tutoring.
- **Negative / Trade-offs:** Requires maintaining four skill definitions and a clear `learningctl.md` operating contract (`DEF-04`, `I9-01`).

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0008: Two-Product Repository Architecture](./0008-two-product-repository-architecture.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & Content Integrity](./0011-immutable-assessments-and-relational-integrity.md)
- [ADR-0012: Unified SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-sqlite-persistence-and-lifecycle.md)

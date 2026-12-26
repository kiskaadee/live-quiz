# ADR-0004: Questionnaire and Rubric Isolation

- Status: Accepted (Amended 2026-12-12)
- Date: 2026-11-10

## Context
A core pedagogical invariant of the assessment model is the blind pass: the learner must demonstrate unassisted performance against an invariant standard without receiving private evaluation criteria while completing the assessment. Under the unified local LMS architecture ([ADR-0010](./0010-unified-local-lms-service.md), [ADR-0012](./0012-unified-sqlite-persistence-and-lifecycle.md)), `lmsd` holds both the registered `questionnaire.json` and `rubric.json` inside its SQLite database while also serving the browser quiz SPA. We needed clear contract, HTTP route/DTO, and UDS IPC safeguards so private evaluation data never leaks to the learner-facing runtime.

## Decision
Enforce strict structural, route/DTO, and server-side IPC separation between the public questionnaire and private rubric contracts:
1. **`questionnaire.json` (Public Presentation Contract):** Contains `schema_version`, question IDs, markdown prompts, diagrams, options, code stubs, timing policy, and author-declared `objectives` (`min_length=1`; see [ADR-0011](./0011-immutable-assessments-and-relational-integrity.md)).
2. **`rubric.json` (Private Evaluation Contract):** Contains expected answers, observable criteria (Complete/Partial/Insufficient), failure-mode diagnoses, misconception signatures, and deterministic mappings to canonical `learning_objective_id`s. Stored inside `lmsd`'s SQLite database (`0600` dedicated OS service user) and supplied exclusively to `quiz-evaluator` via `learningctl` after attempt submission.

```mermaid
flowchart TD
    QD["quiz-designer"] -->|"atomic register (Q, R)"| CTL1["learningctl"]
    CTL1 -->|"UDS IPC"| LMSD["lmsd (SQLite DB, 0600 service user)"]

    LMSD -->|"Public Q DTOs only (Session Capability Token)"| SPA["Browser Quiz SPA"]
    SPA -->|"Answer mutations & Submit"| LMSD

    LMSD -->|"R + Attempt (scoped to terminal attempt_id)"| EVAL["quiz-evaluator"]
    EVAL -->|"Evaluation (bound to attempt_id)"| LMSD
```

### Architectural Safeguards & Boundaries
1. **Strict Route & DTO Isolation:**
   Within `lmsd`, quiz HTTP handlers are scoped to the single active session's public questionnaire DTOs and response mutations. `rubric.json`, grading logic, and unrelated workspaces or assessments are never reachable from HTTP routes or serialized into browser payloads. This boundary MUST be verified by automated route/DTO isolation tests.
2. **Server-Side UDS State Gate for Rubric Retrieval:**
   Because `tutor`, `quiz-evaluator`, and the learner's shell invoke `learningctl` as the same local OS user over UDS IPC, `lmsd` cannot cryptographically distinguish caller personas. Instead, `lmsd` enforces a state gate: rubric retrieval via `learningctl` MUST be scoped to a specific terminal `attempt_id`, and `lmsd` MUST fail closed if any `ACTIVE` or `PAUSED` attempt currently exists for that `assessment_id`.
3. **Recursive Structural Contract Separation:**
   Public and private specifications are maintained as separate strict Pydantic v2 models (`extra="forbid"`, `strict=True`). Because Pydantic v2 does not automatically propagate `extra="forbid"` across nested `BaseModel` boundaries, every public-contract model at every nesting depth must explicitly inherit from a shared strict base model or declare `extra="forbid"` directly. Contract test suites must include negative tests rejecting unexpected evaluation properties at multiple nesting levels (`DEF-01`).
4. **Context-Isolated Post-Hoc Evaluation:**
   `quiz-evaluator` maps `(R, attempt)` → `evaluation` and is invoked only after attempt termination. It accesses `(R, attempt)` through `learningctl` scoped to a terminal `attempt_id`, receives zero conversational history or Tutor notes, and submits `evaluation` bound to `attempt_id` back through `learningctl`. Integrity between `Q`, `R`, `attempt`, and `evaluation` is enforced by `lmsd`'s SQLite foreign keys and row immutability rather than asking the LLM evaluator to verify cryptographic hashes.
5. **Ergonomic Presentation & Explicit Non-Goals:**
   The quiz SPA retains one-question-at-a-time presentation for cognitive ergonomics without security-driven anti-backtracking locks. Automated LLM-based semantic leakage detection across question text is explicitly rejected; prompt clarity remains an authoring responsibility.

## Alternatives Considered
- **Single Unified Assessment JSON with Runtime Filtering:** Rejected. Storing questions and answer keys in one unseparated schema increases the risk of accidental leakage through permissive serialization or schema drift.
- **Separate Unprivileged HTTP Subprocess per Quiz:** Rejected. Reintroduces subprocess lifecycle orchestration, readiness handshakes, and cross-process state synchronization for marginal gain under a single-learner local formative threat model.
- **Automated Semantic Leakage Detection Pipelines:** Rejected. Adds high LLM latency and complexity for a personal formative tool.

## Consequences
- **Positive:** Structural rejection of evaluation fields in public schemas; verifiable application/route/DTO exclusion of `rubric.json` from all browser-facing HTTP endpoints; server-side IPC state gating preventing mid-quiz rubric fetches; context-isolated post-hoc evaluation via `learningctl`.
- **Negative / Trade-offs (Threat-Model Boundary):** Application-layer DTO/route isolation prevents the browser SPA from receiving private rubric data via HTTP responses. It does not guarantee that human- or LLM-authored public prompts are semantically clue-free. On UDS IPC, all local skills run under the learner's UID, so UDS state gating prevents accidental mid-quiz leakage by `tutor` or agent commands rather than defending against an adversarial local user with root access or direct `lmsd` memory inspection (which remain outside this formative single-learner threat model).

## Related Decisions
- [ADR-0003: Static Code Challenges Without Runtime Execution](./0003-static-code-challenges.md)
- [ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack](./0005-python-fastapi-vite-stack.md)
- [ADR-0008: Two-Product Repository Architecture](./0008-two-product-repository-architecture.md)
- [ADR-0009: Modular, Portable Reference Skills Collection](./0009-modular-portable-reference-skills.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & Content Integrity](./0011-immutable-assessments-and-relational-integrity.md)
- [ADR-0012: Unified SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-sqlite-persistence-and-lifecycle.md)

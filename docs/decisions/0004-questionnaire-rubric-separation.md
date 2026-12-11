# ADR-0004: Questionnaire and Rubric Isolation

- Status: Accepted (Amended 2026-12-11 for Unified Local LMS — `CD-01`, `CD-03`)
- Date: 2026-11-10

## Context
A core pedagogical invariant of the assessment model is the blind pass: the learner must demonstrate unassisted performance against an invariant standard without receiving private evaluation criteria while completing the assessment. Under the unified local LMS architecture ([ADR-0010](./0010-unified-local-lms-service.md), [ADR-0012](./0012-unified-encrypted-persistence-and-lifecycle.md)), `lmsd` holds both the registered `questionnaire.json` and `rubric.json` inside its encrypted database while also serving the browser quiz SPA. We needed clear contract, API, and workflow safeguards so private evaluation data never leaks to the learner-facing runtime.

## Decision
Enforce strict structural, route/DTO, and workflow separation between the public questionnaire and private rubric contracts:
1. **`questionnaire.json` (Public Presentation Contract):** Contains question IDs, markdown prompts, diagrams, options, code stubs, `schema_version`, `assessment_id`, and author-declared `objectives` (`min_length=1` for registered assessments; see [ADR-0011](./0011-immutable-assessments-versioning-and-jcs.md)).
2. **`rubric.json` (Private Evaluation Contract):** Contains expected answers, observable criteria (Complete/Partial/Insufficient), failure-mode diagnoses, misconception signatures, `assessment_id`, and `expected_questionnaire_hash` ($H_q$). Stored inside `lmsd`'s encrypted database and supplied exclusively to `quiz-evaluator` via `learningctl` after attempt submission.

```mermaid
flowchart TD
    QD["quiz-designer"] -->|"register (Q, R)"| CTL1["learningctl"]
    CTL1 -->|"UDS IPC"| LMSD["lmsd (Unified Encrypted DB)"]

    LMSD -->|"Public Q DTOs only (F-09 token)"| SPA["Browser Quiz SPA"]
    SPA -->|"Answer mutations & Submit"| LMSD

    LMSD -->|"R + Attempt via learningctl"| EVAL["quiz-evaluator"]
    EVAL -->|"Evaluation via learningctl"| LMSD
```

### Architectural Safeguards & Boundaries
1. **Strict Route & DTO Isolation (`CD-01`):**
   Within `lmsd`, quiz HTTP handlers are strictly scoped to the active session's public questionnaire DTOs and response mutations. `rubric.json`, grading logic, database credentials, and unrelated workspaces or assessments are never reachable from HTTP routes or serialized into browser payloads. This boundary is verified by automated route/DTO isolation tests and Stage 3 acceptance criteria (`S3-01`).
2. **Recursive Structural Contract Separation (`B2.1`, `S1-08`):**
   Public and private specifications are maintained as separate strict Pydantic v2 models (`extra="forbid"`, `strict=True`). Because Pydantic v2 does not automatically propagate `extra="forbid"` across nested `BaseModel` boundaries, every public-contract model at every nesting depth must explicitly inherit from a shared strict base model or declare `extra="forbid"` directly. Contract test suites must include negative tests rejecting unexpected evaluation properties at multiple nesting levels (`DEF-01`).
3. **Context-Isolated Post-Hoc Evaluation (`S1-06`):**
   `quiz-evaluator` operates purely as $f(\text{rubric}, \text{attempt}) \to \text{evaluation}$, invoked only after attempt submission. It accesses `(R, attempt)` strictly through `learningctl`, verifies `assessment_id` and `expected_questionnaire_hash` ($H_q$) correspondence, receives zero conversational history or Tutor notes, and submits `evaluation` back through `learningctl`.
4. **Ergonomic Presentation & Explicit Non-Goals:**
   The quiz SPA retains one-question-at-a-time presentation for cognitive ergonomics without security-driven anti-backtracking locks. Automated LLM-based semantic leakage detection across question text is explicitly rejected; prompt clarity remains an authoring responsibility.

## Alternatives Considered
- **Single Unified Assessment JSON with Runtime Filtering:** Rejected. Storing questions and answer keys in one unseparated schema increases the risk of accidental leakage through permissive serialization or schema drift.
- **Separate Unprivileged HTTP Subprocess per Quiz (`CD-01` Alternative):** Rejected. Reintroduces subprocess lifecycle orchestration, readiness handshakes, and cross-process state synchronization for marginal gain under a single-learner local formative threat model.
- **Automated Semantic Leakage Detection Pipelines:** Rejected. Adds high LLM latency and complexity for a personal formative tool.

## Consequences
- **Positive:** Structural rejection of evaluation fields in public schemas; verifiable application/route/DTO exclusion of `rubric.json` from all browser-facing HTTP endpoints; clean, context-isolated post-hoc evaluation via `learningctl`.
- **Threat-Model Boundary:** Application-layer DTO/route isolation guarantees the browser SPA never receives private rubric data through HTTP responses or DevTools. It does not guarantee that human- or LLM-authored public prompts are semantically clue-free, and local root/debugger inspection of `lmsd` process memory remains outside this formative single-learner threat model.

## Related Decisions
- [ADR-0003: Static Code Challenges Without Runtime Execution](./0003-static-code-challenges.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & RFC 8785 JCS Integrity](./0011-immutable-assessments-versioning-and-jcs.md)
- [ADR-0012: Unified Encrypted SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-encrypted-persistence-and-lifecycle.md)

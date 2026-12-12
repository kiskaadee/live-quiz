# ADR-0011: Immutable Assessment Pairs, Contract Versioning & Content Integrity

- Status: Accepted (Supersedes identity/export contract scope of [ADR-0007](./0007-atomic-json-export-contract.md); Revised 2026-12-12 for Wave 1 EGM Resolution)
- Date: 2026-12-11

## Context
Longitudinal mastery tracking breaks if an assessment's questions or grading rubric silently mutate after a learner takes it, or if engine upgrades silently alter how an existing questionnaire behaves. At the same time, maintaining complex revision graphs (`assessment_version` parent/child chains) creates invalid cross-version comparisons. Earlier decoupled designs also required two-phase registration (`REGISTERING` / `ABORTED` tombstones) and a cross-product 3-layer RFC 8785 JCS hashing pipeline (`B2.2`/`B2.3`) to bind loose JSON files across separate processes. Now that `lmsd` owns all definitions, attempts, and evaluations inside one ACID SQLite database, we can enforce immutability and 4-way integrity directly through relational constraints and strict Pydantic validation.

## Decision
Establish immutable coordinated assessment pairs, single-transaction registration, relational 4-way integrity, and simple fail-closed contract versioning (`BL-01`, `BL-02`, `S1-03`, `S1-05`, `S1-08`, `CD-02`, `D-3`, `D-7`, `Z-1`, `Z-2`, `Z-5(a)`):

1. **Immutable Coordinated Pairs, Flat Identity & Global Curriculum Catalog (`BL-01`, `BL-02`, `S1-08`, `D-7`):**
   - An assessment definition is an immutable coordinated pair $A = (Q, R)$ (`questionnaire.json` + `rubric.json`) identified by a flat, opaque `assessment_id` allocated by `lmsd`.
   - Modifying either $Q$ or $R$ requires registering a fresh pair under a new `assessment_id`. `assessment_version` and parent/child version lineage are permanently eliminated and rejected fail-closed (`extra="forbid"`) at all contract boundaries (`S1-08`).
   - **Global Catalog vs. Workspace Provenance (`D-7`):** Competencies and learning objectives live in a **global OS-wide catalog** with M:N Competency $\leftrightarrow$ Objective and Assessment $\leftrightarrow$ Objective relationships (Competency $\leftrightarrow$ Assessment is derived), while registered assessments carry workspace-scoped provenance (`workspace_id`). Longitudinal mastery is tracked exclusively through shared `learning_objective_id` links.
2. **Single-Transaction Atomic Registration (`Z-1`):**
   - Registration is a single atomic `BEGIN IMMEDIATE` transaction (`learningctl register Q R`). `lmsd` validates both `questionnaire.json` and `rubric.json` strictly (`extra="forbid"`, `strict=True`), verifies objective references (`min_length=1`), allocates `assessment_id`, computes the optional lightweight audit fingerprint of $Q$, and commits `AVAILABLE` in one shot—rolling back cleanly on any failure.
   - Two-phase `REGISTERING` rows, `incomplete_registrations` status sections, and `ABORTED` tombstones (`S1-11`) are eliminated.
3. **Relational 4-Way Integrity & Lightweight Audit Fingerprint (`Z-2`, `D-3`):**
   - **Relational Integrity:** Because $Q$, $R$, `attempt`, and `evaluation` all live inside one ACID SQLite database owned by `lmsd`, 4-way correspondence is enforced by `PRAGMA foreign_keys = ON` (`assessment_id` and `attempt_id`) and immutable rows—eliminating the custom `B2.2` lexical parser, RFC 8785 JCS library dependency, and raw-byte conformance suite (`DEF-02` retired).
   - **Strict Structural Validation:** Pydantic v2 `strict=True` and recursive `extra="forbid"` enforce exact field types (including integer fields) and reject undeclared evaluation properties in `questionnaire.json` ([ADR-0004](./0004-questionnaire-rubric-separation.md)).
   - **Explicit `attempt_id` Binding (`D-3`):** Every `evaluation` binds explicitly to `attempt_id` (not merely `assessment_id`), with server-side `1:1` uniqueness per `attempt_id` (idempotent on identical retry, fail-closed on mismatch) so reassessments against the same `assessment_id` can never cross-bind evaluations. Neither `quiz-evaluator` nor `tutor` performs SHA-256 hex verification.
   - **Optional Audit Fingerprint:** If a content digest of $Q$ is stored for auditability or deduplication, `lmsd` computes `SHA-256` over stdlib `json.dumps(q, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
4. **Contract Versioning & Explicit Authoring (`S1-03`, `S1-05`, `CD-02`, `Z-5(a)`):**
   - **Simple Integer `schema_version` (`Z-5(a)`):** `questionnaire.json` carries a top-level integer `schema_version` (starting at `1`). `lmsd` and offline `validate` fail closed with `UNSUPPORTED_SCHEMA_VERSION` on unknown versions. Formal multi-release deprecation/retirement policies and retired-version paused-attempt UX are deferred until a breaking `schema_version: 2` actually exists.
   - **Explicit Behavioral Authoring (`S1-03`, `CD-02`):** All assessment-significant configuration (`schema_version`, timing policy, interaction primitives/constraints, `objectives` with `min_length=1`, behavioral rules) must be explicitly authored. Omission is allowed only with frozen *"absent / not applicable"* meaning (e.g. optional stimulus/grouping attachments); schemas distinguish absent keys vs. `null` vs. `[]`, and Pydantic never injects hidden behavioral defaults.
   - **No In-Place Pair Rewrites (`S1-05`):** Registered $(Q, R)$ pairs are never modified in place and `lmsd`/`learningctl` provide no mechanical `clone-upgrade` transformation. Replacements require fresh authored, reviewed, co-validated $(Q', R')$ pairs under a new `assessment_id` with explicit learner consent. Ordinary DB schema migrations are outside this prohibition.

### Deferred Implementation Boundaries (Explicitly Unresolved)
- **`DEF-01`:** Exact field names and `.schema.json` specs for `questionnaire.json`, `rubric.json`, attempt payloads (including `schema_version` provenance), and `evaluation.json`, plus recursive `extra="forbid"` / `strict=True` negative nesting tests.

## Alternatives Considered
- **Two-Phase `REGISTERING` → `AVAILABLE` / `ABORTED` Tombstones (`Z-1` Rejected):** Eliminated because `lmsd` can validate $(Q, R)$ and allocate `assessment_id` atomically inside one `BEGIN IMMEDIATE` transaction.
- **3-Layer RFC 8785 JCS + Custom `B2.2` Parser + LLM Hash Verification (`Z-2` Rejected):** Eliminated because SQLite foreign keys and immutable rows in a single ACID DB enforce 4-way `(Q, R, attempt, evaluation)` integrity without cross-product canonicalization machinery or asking an LLM to verify hex digests.
- **Retaining `assessment_version` Lineage Chains (`BL-02` Rejected):** Adds version-graph complexity when shared `learning_objective_id` links already track longitudinal mastery cleanly.
- **Formal Pre-v1 Deprecation/Retirement Machinery (`Z-5(a)` Rejected):** Premature before a breaking v2 questionnaire schema exists.

## Consequences
- **Positive:** Atomic registration with zero half-registered state; rock-solid relational 4-way integrity via SQLite foreign keys and `attempt_id` `1:1` evaluation uniqueness; zero custom JSON parser or JCS library dependency; clean flat assessment identity.
- **Negative / Trade-offs:** Any substantive edit to a registered assessment requires registering a new `assessment_id`; if a breaking `schema_version: 2` is introduced later, retirement policy will be designed when needed.

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0007: Atomic Versioned JSON Export Contract](./0007-atomic-json-export-contract.md) *(Superseded)*
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0012: Unified SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-encrypted-persistence-and-lifecycle.md)

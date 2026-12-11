# ADR-0011: Immutable Assessment Pairs, Contract Versioning & RFC 8785 JCS Integrity

- Status: Accepted (Supersedes identity/export contract scope of [ADR-0007](./0007-atomic-json-export-contract.md))
- Date: 2026-12-11

## Context
Longitudinal mastery tracking breaks if an assessment's questions or grading rubric silently mutate after a learner takes it, or if engine upgrades silently alter how an existing questionnaire behaves. At the same time, maintaining complex revision graphs (`assessment_version` parent/child chains) creates invalid cross-version comparisons and unnecessary schema complexity. We needed an immutable assessment identity model, a strict canonical hashing boundary, a clear two-phase registration lifecycle, and a disciplined contract-versioning policy.

## Decision
Establish immutable coordinated assessment pairs, flat lineage-free identities, unified 4-pillar contract versioning, and 3-layer RFC 8785 JCS integrity (`BL-01`–`BL-03`, `B2.1`–`B2.2`, `S1-01`–`S1-08`, `S1-11`, `CD-01`, `CD-02`):

1. **Immutable Coordinated Pairs & Flat Identity (`BL-01`, `BL-02`, `S1-08`):**
   - An assessment definition is an immutable coordinated pair $A = (Q, R)$ (`questionnaire.json` + `rubric.json`) identified by a flat, opaque `assessment_id` allocated by `lmsd`.
   - Modifying either $Q$ or $R$ requires registering a fresh pair under a new `assessment_id`. `assessment_version` and parent/child version lineage are permanently eliminated and rejected fail-closed (`extra="forbid"`) at all contract boundaries (`S1-08`).
   - Competency $\leftrightarrow$ Objective and Assessment $\leftrightarrow$ Objective relationships are M:N (Competency $\leftrightarrow$ Assessment is derived). Longitudinal progress is tracked exclusively through shared `learning_objective_id` references.
2. **Two-Phase Registration Lifecycle & `ABORTED` Tombstones (`BL-07`, `S1-11`):**
   - Registration follows `REGISTERING` $\to$ `AVAILABLE` / `ABORTED`. `assessment_id` is allocated in `REGISTERING` *before* final $H_q$ calculation and is never reused.
   - Only `AVAILABLE` definitions are discoverable for execution or reassessment.
   - Incomplete `REGISTERING` records are persistent state (no automatic TTL expiry) surfaced in a dedicated `incomplete_registrations` section of `learningctl status` (workspace-scoped by default, cross-workspace with `--all`). `Tutor` cannot auto-finalize or auto-abort them without explicit authorization.
   - Aborted registrations transition to lightweight permanent `ABORTED` tombstones hidden from learner-facing `status`/`--all`, purging unverified draft $Q$/$R$ payloads while retaining the permanent `assessment_id` reservation and administrative audit metadata (`assessment_id`, state, timestamp, reason).
3. **Cryptographic Binding & 3-Layer RFC 8785 JCS Hashing (`BL-03`, `B2.1`–`B2.3`, `S1-06`, `S1-07`, `CD-01`):**
   - Registered $Q$ and $R$ both embed `assessment_id`; $R$ embeds `expected_questionnaire_hash` ($H_q$).
   - $H_q = \operatorname{SHA256}(\operatorname{JCS}(Q))$ is computed over the **original parsed JSON tree** after strict validation (`extra="forbid"`, `strict=True`)—never Pydantic's `model_dump()`.
   - **3-Layer Pipeline (Single Unified LMS Implementation):**
     - **Layer 1 (Strict `B2.2` Input Profile, scoped strictly to `questionnaire.json`):** Valid UTF-8 without BOM; reject unpaired UTF-16 surrogates and Unicode noncharacters; perform **no** Unicode normalization (preserve exact decoded code points, accepting NFC/NFD as-is); reject duplicate keys after unescaping; reject `NaN`/`Infinity`/`-Infinity`; reject all float/exponent lexical tokens (`600.0`, `1e0`, `1e400`) and enforce integers in $[-(2^{53}-1), +(2^{53}-1)]$. This integer-only restriction does **not** apply to attempt/evaluation payloads.
     - **Layer 2 (Full RFC 8785 JCS Canonicalizer):** Uses an established, standards-compliant full RFC 8785 library (never a hand-written serializer) operating on Layer 1 output to emit canonical UTF-8 bytes.
     - **Layer 3 (`SHA-256`):** Lowercase hex digest of Layer 2 bytes.
   - **Canonical Persistence (`S1-07`):** `lmsd` persists the Layer 2 RFC 8785 JCS canonical UTF-8 bytes alongside $H_q$ for every `AVAILABLE` questionnaire (authoring whitespace and key order are intentionally discarded while `B2.2` code points remain intact).
   - **Verification Authority (`S1-06`):** `lmsd` independently validates the complete $(Q, R)$ pair, active `schema_version` policy, and recomputes $H_q$ during registration (never trusting caller-supplied hashes). `quiz-evaluator` verifies `assessment_id` and `expected_questionnaire_hash` correspondence between $R$ and `attempt` and propagates provenance into `evaluation`. `lmsd` verifies full 4-way $(Q, R, \text{attempt}, \text{evaluation})$ correspondence at consolidation. `Tutor` performs zero cryptographic verification.
   - **Conformance Suite (`DEF-02`):** The unified LMS JCS implementation is verified by a mandatory raw-byte CI conformance test suite (official RFC 8785 vectors + `B2.2` negative parser vectors + evaluation/telemetry float vectors).
4. **Unified 4-Pillar Contract Versioning (`S1-01`–`S1-05`, `CD-02`):**
   - **Scope (`S1-01`):** `questionnaire.json`'s top-level `schema_version` (covered by $H_q$) governs four pillars: (1) document structure & validation, (2) frozen semantics of omitted optional fields, (3) assessment-significant runtime interpretation, and (4) questionnaire-defined response/payload semantics. It excludes cosmetic UI styling and internal refactoring. Attempt records explicitly carry contract-version provenance (`DEF-01`).
   - **Semantic Immutability (`S1-02`):** A new `schema_version` is required only when the **normative contract** changes across those four pillars (including resolving genuine spec ambiguity). Spec-compliance bug fixes, cosmetic/accessibility improvements, and equivalent renderer upgrades retain the existing version; engine build provenance is separate from contract versioning.
   - **Explicit Behavioral Authoring (`S1-03`, `CD-02`):** All assessment-significant configuration (`schema_version`, timing policy, interaction primitives/constraints, `objectives`, behavioral rules) must be explicitly authored. Omission is allowed only with frozen *"absent / not applicable"* meaning (e.g. optional stimulus/grouping attachments; `assessment_id` omitted only in pre-registration offline draft `validate`). Schemas must distinguish absent keys vs. `null` vs. `[]`, and Pydantic must never inject hidden behavioral defaults. Every executable/registered questionnaire unconditionally requires `assessment_id` and non-empty `objectives` (`min_length=1`).
   - **Support, Retirement & Retention (`S1-04`):** Released `schema_version` specs are permanently frozen. Runtime support may be retired only at a major-release boundary after explicit deprecation notice. Execution and registration fail closed with `UNSUPPORTED_SCHEMA_VERSION` for unsupported/retired versions. Historical `AVAILABLE` pairs remain intact in the DB ($\text{Runnable}(A) = \text{RegistryAvailable}(A) \land \text{EngineSupports}(A.\text{schema\_version})$), historical evaluations/audits remain independent of current runtime support, and paused attempts on retired versions are preserved and surfaced without silent discard or reinterpretation ([ADR-0012](./0012-unified-encrypted-persistence-and-lifecycle.md)).
   - **No Mechanical Pair Migration (`S1-05`):** `lmsd` and `learningctl` prohibit in-place pair rewrites and Registry-side `clone-upgrade` / derived-pair registration. Cross-version replacements require freshly authored, reviewed, co-validated $(Q', R')$ pairs under a new lineage-free `assessment_id` with explicit learner consent. External authoring-side draft helpers producing unregistered drafts remain permitted; ordinary DB schema migrations are outside this prohibition.

### Deferred Implementation Boundaries (Explicitly Unresolved)
- **`DEF-01`:** Exact field names and `.schema.json` specs for `questionnaire.json`, `rubric.json`, attempt payloads (including contract-version provenance spelling), and `evaluation.json`, plus recursive `extra="forbid"` / `strict=True` negative nesting tests.
- **`DEF-02`:** Concrete Python RFC 8785 library selection (`rfc8785` / `jcs` candidates) and raw-byte CI conformance test vector assembly.
- **`DEF-04` / `DEF-05`:** Exact `ABORTED` tombstone columns, admin audit inspection CLI, and active registration-version policy configuration mechanics.

## Alternatives Considered
- **Retaining `assessment_version` Lineage Chains:** Rejected (`BL-02`). Adds version-graph complexity and invalid longitudinal comparisons when shared `learning_objective_id` links already track mastery cleanly.
- **Hashing Pydantic `model_dump()` Output:** Rejected (`B2.1`). Couples cryptographic identity to internal Python model refactors and default injection.
- **Registry-Side `clone-upgrade` Migration:** Rejected (`S1-05`). Risks rubric drift and hidden-default behavior changes without pedagogical review or learner consent.

## Consequences
- **Positive:** Deterministic cryptographic binding between $Q$, $R$, attempts, and evaluations; zero silent behavioral drift across engine upgrades; clean historical auditability even after contract-version retirement.
- **Negative / Trade-offs:** Any substantive edit to a registered assessment requires registering a new `assessment_id`; strict `B2.2` parsing rejects float tokens in `questionnaire.json`.

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0007: Atomic Versioned JSON Export Contract](./0007-atomic-json-export-contract.md) *(Superseded)*
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0012: Unified Encrypted SQLite Persistence, Interaction Lifecycle & Verified Backups](./0012-unified-encrypted-persistence-and-lifecycle.md)

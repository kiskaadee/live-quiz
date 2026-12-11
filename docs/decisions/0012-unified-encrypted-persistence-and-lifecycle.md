# ADR-0012: Unified Encrypted SQLite Persistence, Interaction Lifecycle & Verified Backups

- Status: Accepted (Supersedes [ADR-0006](./0006-ephemeral-sqlite-session-journal.md) and file-export handoff scope of [ADR-0007](./0007-atomic-json-export-contract.md))
- Date: 2026-12-11

## Context
Earlier designs split persistence across three separate domains: an encrypted Learning Registry database, ephemeral per-attempt SQLite journals with `flock` lockfiles (`ADR-0006`), and pre-consolidation filesystem staging directories (`S1-16`/`S1-17`). That topology required cross-domain crash reconciliation, lockfile pruning rules, and a separate encryption/permissions/backup lifecycle for staged files. Under `CD-03`, we collapsed all persistence into `lmsd`'s single OS-wide encrypted SQLite database while preserving canonical mastery purity, crash-safe active sessions, reversible abandonment, and verified encrypted backups.

## Decision
Persist all assessment definitions, active/paused sessions, pre-consolidation records, and canonical consolidated mastery state inside **one OS-wide encrypted SQLite database** (WAL mode; `SQLCipher` remains a candidate, not a selected driver) owned exclusively by `lmsd` (`CD-03`, `BL-06`, `BL-09`, `S1-04`, `S1-15`, `S1-17`):

1. **Strict Logical Table Separation & Canonical Purity (`CD-03`, `BL-09`):**
   - Within the single encrypted DB, logically distinct tables separate:
     1. **Immutable Definitions:** Registered `(Q, R)` pairs (canonical JCS UTF-8 bytes + $H_q$), `REGISTERING` entries, `ABORTED` tombstones, workspaces, competencies, and objectives ([ADR-0011](./0011-immutable-assessments-versioning-and-jcs.md)).
     2. **Active & Paused Sessions:** In-progress attempt state, answer drafts/submissions, monotonic active-time scalar (`accumulated_active_ns`), immutable `time_limit_ns`, and a direct reference to the immutable `(assessment_id, H_q)` definition in the same DB (eliminating duplicated external journal snapshots).
     3. **Pre-Consolidation Payloads:** Submitted attempt records, post-hoc `evaluation` records submitted by `quiz-evaluator` via `learningctl`, and lightweight structured debrief checkpoints (never full chat transcripts).
     4. **Canonical Consolidated Ledger:** Finalized `CONSOLIDATED` mastery records, append-only lifecycle events, and bundle-bound idempotency receipts.
   - Mastery and competency queries read **exclusively** from `CONSOLIDATED` canonical records; unconsolidated and `ABANDONED` rows never pollute canonical mastery state.
2. **Crash-Safe Active Sessions & Retired-Version Visibility (`S1-04`, `CD-03`, `ADR-0005`):**
   - Every answer autosave, pause, submission, and monotonic timing checkpoint commits atomically in SQLite (`BEGIN IMMEDIATE`), preserving durability across crashes, tab refreshes, and system sleep.
   - `learningctl status` (`--json`, `--all`) is a single read-only query against `lmsd` with zero mutation side effects.
   - Active and paused attempts whose `schema_version` has since been retired by an engine upgrade are **never** silently discarded or reinterpreted; `learningctl status` surfaces them as recoverable (via a supporting engine release) but not executable by the currently installed engine (`S1-04`).
3. **Interaction Lifecycle, Derived `awaiting_evaluation` & Reversible Abandonment (`BL-09`, `S1-17`, `CD-03`):**
   - **Five Canonical States:** `PENDING_DEBRIEF`, `DEFERRED`, `PENDING_CONSOLIDATION`, `CONSOLIDATED`, and `ABANDONED`.
   - **Derived Read-Only `awaiting_evaluation`:** When `learningctl status` observes a submitted attempt record in the unified DB whose corresponding evaluation record is absent, it surfaces a strictly derived, read-only `awaiting_evaluation` classification—never persisted as a 6th lifecycle state, never a transition target, and causing zero DB mutation or automatic evaluation. Any inconsistent or malformed state is surfaced explicitly as an anomaly.
   - **Reversible Abandonment:** Abandonment separates append-only historical events from reversible current disposition. `ABANDONED` interactions remain hidden from default `learningctl status` and `--all`; their pre-consolidation payloads (submitted attempt, evaluation, structured debrief checkpoints) remain retained in the encrypted DB without authorizing automatic revival (reconsideration to `DEFERRED` or a new attempt requires an explicit learner request).
   - **Atomic Bundle-Bound Consolidation:** Before committing `CONSOLIDATED`, `lmsd` verifies full 4-way $(Q, R, \text{attempt}, \text{evaluation})$ correspondence (`S1-06`). The `CONSOLIDATED` transition and its idempotency receipt commit in a single ACID transaction bound to the complete normalized `(attempt, evaluation, Tutor observations)` bundle: identical retries return the existing receipt, while mismatched retries fail closed.
4. **Out-of-Band Key Isolation & Verified Encrypted Backups (`BL-06`, `S1-15`):**
   - **Non-TPM Key Isolation:** Encryption key material is protected outside workspaces and separate from DB backup directories, and is strictly inaccessible via `learningctl` (out-of-band admin escrow/import only). Key loss or unavailability is reported as a recoverability failure, never misclassified as DB corruption.
   - **5-Step Stage-Then-Verify Backup Pipeline:** `lmsd` produces encrypted-to-encrypted Online Backup API snapshots on schedule and before disruptive operations (`S1-10` schema migrations):
     1. Write staged encrypted snapshot via Online Backup API.
     2. Independently reopen the staged snapshot using the selected DB engine and key.
     3. Run engine-specific integrity checks and verify expected schema version and essential metadata.
     4. Atomically promote the staged snapshot into the verified backup catalog (discarding staging on failure).
     5. Never prune or discard the last verified recovery point on backup or verification failure.
   - **Three Distinct Recovery Guarantees:** Preserve explicit separation between (a) **artifact integrity** (staged snapshot passes keyed integrity/schema verification), (b) **cryptographic recoverability** (required key material remains available alongside valid backups), and (c) **operational recoverability** (admin restore procedures and periodic restore drills, not required before every backup promotion).

### Deferred Implementation Boundaries (Explicitly Unresolved)
- **`DEF-03`:** Session idle/disconnect pause-timeout mechanics (`CLOCK_BOOTTIME` / `boot_id` if needed).
- **`DEF-04`:** Exact `learningctl status` JSON schema (including retired-version paused-attempt fields and `awaiting_evaluation` representation), consolidation normalization/digest/receipt schema, structured debrief checkpoint schema, and optional read-only JSON export.
- **`DEF-05`:** Encrypted DB driver selection (`SQLCipher` candidate), concrete backup integrity-check primitive, credential storage (`LoadCredentialEncrypted=` vs. keyfile), admin key-escrow/migrate/restore tooling, backup schedule, retention thresholds, and external sync target.

## Alternatives Considered
- **Separate Ephemeral SQLite Journals + `E1` Filesystem Staging (`ADR-0006`, former `S1-16`/`S1-17`):** Rejected via `CD-03`. Required cross-process `flock` inspection/pruning, separate `E1` at-rest encryption/permissions/backups, and multi-domain crash reconciliation.
- **Two SQLite Databases Inside `lmsd` (Canonical DB + Working/Session DB):** Rejected via `CD-03`. Reintroduces cross-DB two-phase commit/crash recovery at consolidation time and a second encryption/migration/backup lifecycle.
- **Bundling Wrapped Key Material Inside DB Backups:** Rejected (`S1-15`). Violates key separation and turns backup exposure into full rubric/history compromise.

## Consequences
- **Positive:** True single-store ACID transactions from attempt start to `CONSOLIDATED`; automatic at-rest encryption, permissions, and verified Online Backup coverage for all active and pre-consolidation data; eliminates `flock` and `E1` filesystem failure modes; single-query read-only `learningctl status`.
- **Negative / Trade-offs:** Answer autosaves share the encrypted WAL database with registry operations (negligible contention for a single local learner with serialized `lmsd` writes); encrypted backups include unconsolidated/abandoned JSON payloads (minimal single-learner footprint).

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack](./0005-python-fastapi-vite-stack.md)
- [ADR-0006: Ephemeral SQLite Session Journal & Recovery](./0006-ephemeral-sqlite-session-journal.md) *(Superseded)*
- [ADR-0007: Atomic Versioned JSON Export Contract](./0007-atomic-json-export-contract.md) *(Superseded)*
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & RFC 8785 JCS Integrity](./0011-immutable-assessments-versioning-and-jcs.md)

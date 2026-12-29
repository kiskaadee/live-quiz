# ADR-0012: Unified SQLite Persistence, Interaction Lifecycle & Verified Backups

- Status: Accepted (Supersedes [ADR-0006](./0006-ephemeral-sqlite-session-journal.md) and file-export handoff scope of [ADR-0007](./0007-atomic-json-export-contract.md); Revised 2026-12-12)
- Date: 2026-12-11

## Context
Earlier designs split persistence across three separate domains (a separate encrypted registry DB, ephemeral per-attempt SQLite journals with `flock`, and intermediate filesystem staging directories) and layered enterprise DBA machinery (`SQLCipher`, out-of-band key escrow, a 5-step backup catalog, and distributed-style bundle-hash consolidation receipts) onto a single-learner local Linux host. Because [ADR-0004](./0004-questionnaire-rubric-separation.md) and [ADR-0005](./0005-python-fastapi-vite-stack.md) already place local `root` access outside this formative threat model and host full-disk encryption (LUKS) covers physical theft, `lmsd`'s `0600` OS service-user permissions already isolate the database from learner and agent shells. We needed a single-database persistence, lifecycle, and backup design proportionate to this threat model.

## Decision
Persist all assessment definitions, active/paused sessions, pre-consolidation records, and canonical consolidated mastery state inside **one OS-wide stdlib `sqlite3` database** (WAL mode, `PRAGMA foreign_keys = ON`, `0600` dedicated OS service-user permissions) owned exclusively by `lmsd`:

1. **Strict Logical Table Separation & Canonical Purity:**
   - Within the single SQLite DB, logically distinct tables separate:
     1. **Global Catalog & Immutable Definitions:** Global competencies and learning objectives, workspaces, and immutable registered `(Q, R)` pairs (row existence in `assessments` encodes `AVAILABLE`, with workspace-scoped provenance; `learningctl` projects the status at the DTO boundary rather than storing a single-value column; [ADR-0011](./0011-immutable-assessments-and-relational-integrity.md)).
     2. **Active & Paused Attempts:** In-progress attempt state, answer drafts/submissions, monotonic active-time scalar (`accumulated_active_ns`), immutable `time_limit_ns`, and a foreign-key reference to the immutable `assessment_id` in the same DB.
     3. **Pre-Consolidation Payloads:** Terminal attempt records (`COMPLETED`, `CLOSED_EARLY`, `TIMED_OUT`), `1:1` `evaluation` records bound to `attempt_id`, and lightweight structured debrief checkpoints (never full chat transcripts).
     4. **Canonical Consolidated Ledger:** Finalized `CONSOLIDATED` mastery records derived from assessments, alongside append-only contextual learning observations (`INTRODUCED`, `EXPLORED`, `PRACTICED`) that `tutor` may record independently during regular learning dialogues.
   - Mastery and competency queries read **exclusively** from `CONSOLIDATED` canonical records; `OPEN` and `ABANDONED` rows never pollute canonical mastery state.
2. **Attempt Lifecycle, Crash Recovery & Response State Triad ([ADR-0005](./0005-python-fastapi-vite-stack.md)):**
   - Every answer autosave, pause, submission, and bounded periodic timing checkpoint commits atomically in SQLite (`BEGIN IMMEDIATE`).
   - **Attempt State Transitions:**
     - `ACTIVE → PAUSED`: Triggered by explicit learner pause, `lmsd` crash/reboot startup reconciliation, or optional idle/disconnect timeout (`DEF-03`); immediately invalidates the session token.
     - `PAUSED → ACTIVE`: Triggered by explicit learner resume via `learningctl`, which mints a fresh single-use session capability token.
     - `ACTIVE / PAUSED → CLOSED_EARLY`: Triggered by explicit learner early termination (in the SPA or via `learningctl`).
     - `ACTIVE → TIMED_OUT`: Triggered lazily inside `BEGIN IMMEDIATE` when elapsed monotonic active time reaches `time_limit_ns`.
     - `ACTIVE → COMPLETED`: Triggered by explicit final submission when every item is in `SUBMITTED` state.
   - **Startup Reconciliation:** On `lmsd` boot, any attempt left in `ACTIVE` state from a prior daemon process or host reboot MUST atomically transition to `PAUSED` at its last committed `accumulated_active_ns` (never subtracting pre-crash or pre-reboot `CLOCK_MONOTONIC` timestamps).
   - **Terminal States & Response State Triad:** `COMPLETED` requires explicit final submission with every item in `SUBMITTED` state; `TIMED_OUT` and `CLOSED_EARLY` decouple termination from per-item states (they may commit with any mix of `SUBMITTED`, `DRAFT`, and `UNANSWERED` items, including all-`SUBMITTED` if time expires while reviewing). Once any terminal state commits, it is immutable.
3. **3-State Interaction Disposition, Derived Sub-Phases & Consolidation Idempotency:**
   - **Definition of Interaction:** An **interaction** is the `1:1` post-attempt workflow state attached to a single terminal `attempt_id` (a reassessment against the same `assessment_id` creates a new `attempt_id` and its own `1:1` interaction).
   - **Three Persisted Dispositions:** Every post-attempt interaction holds one persisted disposition:
     - `OPEN`: Active pre-consolidation interaction (carries a lightweight nullable `deferred_at` timestamp when the learner defers debrief, so `tutor` can track deferred debriefs without extra persisted states).
     - `CONSOLIDATED`: Finalized canonical mastery record.
     - `ABANDONED`: Reversible disposition hidden from default `learningctl status` and `--all` (discoverable via `--include-abandoned`), retaining its payloads without automatic revival; reconsideration back to `OPEN` or starting a new attempt requires an explicit learner request.
   - **Derived Read-Only Sub-Phases:** For `OPEN` interactions, `learningctl status` derives the sub-phase purely from unified DB state with zero mutation:
     - `awaiting_evaluation`: Terminal attempt exists in the DB, `evaluation` row for `attempt_id` is absent.
     - `awaiting_debrief`: Both terminal attempt and `evaluation` row for `attempt_id` exist.
   - **Pre-Evaluation Abandonment:** Because `OPEN` covers both sub-phases, a learner may explicitly transition an unevaluated terminal attempt (e.g. an empty `TIMED_OUT` attempt in `awaiting_evaluation`) directly to `ABANDONED`.
   - **Relational Consolidation Idempotency:** `lmsd` verifies that the terminal `attempt_id` and its `1:1` `evaluation` belong to the same immutable `assessment_id` via foreign keys and commits `CONSOLIDATED` in one `BEGIN IMMEDIATE` transaction. Consolidation idempotency is enforced by `UNIQUE(attempt_id)` on the canonical consolidation table, returning `ALREADY_CONSOLIDATED` on duplicate calls.
4. **Simple Verified SQLite Online Backups:**
   - **OS Isolation Without Live DB Encryption:** Stdlib `sqlite3` is protected at rest on the host by `lmsd`'s `0600` dedicated OS service-user permissions (preventing learner/agent shell access) and host full-disk encryption (LUKS). If off-host backup sync is added later, backup files are encrypted externally (e.g. `age` or `restic`).
   - **Simple Verified Online Backup Pipeline:** Triggered before schema migrations and on schedule via an external systemd `.timer` (never relying solely on an in-process timer). Executed **off the `asyncio` event loop** (worker thread/process) using SQLite's Online Backup API (`conn.backup()`):
     1. Stage backup to a temporary file **on the same filesystem** as the backup destination (preventing cross-mount `EXDEV` rename failures).
     2. Run `PRAGMA quick_check` against the staged backup, then switch it to `PRAGMA journal_mode = DELETE` so the promoted file is a self-contained single-file artifact readable without sidecars (including on read-only storage).
     3. `fsync` the staged file, atomically promote via `os.replace()`, unlink any stale destination `-wal`/`-shm` sidecars, and `fsync` the parent directory—discarding staging on failure and never overwriting the last verified backup. Missing backup and database parent directories are created privately at mode `0700` and DB/sidecar files enforced at `0600`.

### Deferred Implementation Boundaries (Explicitly Unresolved)
- **`DEF-03`:** Optional session idle/disconnect pause-timeout mechanics.
- **`DEF-04` *(Implemented)*:** `learningctl status` JSON schema (including `deferred_at`, derived `awaiting_evaluation`/`awaiting_debrief` fields, `--include-abandoned`), structured debrief checkpoint schema, read-only JSON export contract, and runtime CLI commands are specified in [`docs/learningctl.md`](../learningctl.md) and `schemas/cli/` and implemented on `main`.
- **`DEF-05` *(Implemented; Optional Automated Off-Host Sync Deferred)*:** Verified atomic `restore_db()` (with optional pre-restore safety backup and raw corrupt-DB forensic copy), `prune_backups()` (`--keep`), out-of-band `lmsd-admin` (`provision`/`health`/`migrate`/`backup`/`restore`), `packaging/systemd/lmsd-backup.{service,timer}` (`OnCalendar=daily`, `RandomizedDelaySec=15m`, `--keep 14`), `tests/test_packaging_wheel.py`, and `packaging/README.md` are implemented on `main` ([PR #21](https://github.com/kiskaadee/live-quiz/pull/21), [PR #22](https://github.com/kiskaadee/live-quiz/pull/22), [PR #23](https://github.com/kiskaadee/live-quiz/pull/23)). Only optional automated off-host encrypted backup sync wiring (`age`/`restic` manual recipes are documented in `packaging/README.md`) remains deferred.

## Alternatives Considered
- **Live `SQLCipher` DB Encryption & Out-of-Band Key Escrow:** Rejected. Adds heavy native packaging friction (especially on NixOS/Python) and permanent key-loss risk without closing a threat-model gap when `0600` OS service permissions isolate learner/agent shells, LUKS covers physical theft, and local `root` is outside the threat model.
- **5-Step Verified Backup Catalog & 3-Guarantee Taxonomy:** Rejected. Enterprise DBA overhead unnecessary for a single-learner local SQLite DB of a few megabytes.
- **5 Persisted Interaction States + Bundle-Hash Receipts:** Rejected. Distributed-network machinery unnecessary over local UDS IPC to an ACID SQLite DB where `UNIQUE(attempt_id)` and a nullable `deferred_at` timestamp handle idempotency and deferral cleanly.
- **Separate Ephemeral Journals + Intermediate Filesystem Staging:** Rejected. Required cross-process `flock` inspection/pruning and multi-domain crash reconciliation.

## Consequences
- **Positive:** Zero third-party DB driver dependencies (stdlib `sqlite3`); single-store ACID transactions from attempt start to `CONSOLIDATED`; 3-state interaction model with pre-evaluation abandonment; non-blocking, crash-safe verified backups; zero `flock`, intermediate staging, or `SQLCipher` operational burden.
- **Negative / Trade-offs:** Answer autosaves share the WAL SQLite DB with registry operations (low write contention for a single local learner); off-host backup confidentiality relies on external file encryption (`age`/`restic`) if remote sync is added later.

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0005: Python/FastAPI Backend and Vite Plus (`vp`) Frontend Stack](./0005-python-fastapi-vite-stack.md)
- [ADR-0006: Ephemeral SQLite Session Journal & Recovery](./0006-ephemeral-sqlite-session-journal.md) *(Superseded)*
- [ADR-0007: Atomic Versioned JSON Export Contract](./0007-atomic-json-export-contract.md) *(Superseded)*
- [ADR-0009: Modular, Portable Reference Skills Collection](./0009-modular-portable-reference-skills.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)
- [ADR-0011: Immutable Assessment Pairs, Contract Versioning & Content Integrity](./0011-immutable-assessments-and-relational-integrity.md)

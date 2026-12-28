# `learningctl` Black-Box CLI Contract

**Scope:** Agent-facing and learner-facing command grammar, `.learning-workspace` marker schema, JSON output envelopes, and error/exit-code taxonomy for the unified local LMS (`DEF-04`).  
**Architectural Authority:** [docs/architecture.md](./architecture.md), [ADR-0010](./decisions/0010-unified-local-lms-service.md), [ADR-0011](./decisions/0011-immutable-assessments-and-relational-integrity.md), [ADR-0012](./decisions/0012-unified-sqlite-persistence-and-lifecycle.md), [docs/acceptance-framework.md](./acceptance-framework.md).  
**Schemas:** [schemas/](../schemas/) (`DEF-01`) and [schemas/cli/](../schemas/cli/) (`DEF-04`).

---

## 1. Security & Privilege Boundary

- `learningctl` is the **sole interface** between AI agent skills (`skills/`) and `lmsd` (communicating over private typed UDS IPC, `ipc_version: 1`, in `src/live_quiz/ipc/protocol.py`).
- Agents and learner shells MUST NOT access the SQLite database file directly (`0600` dedicated OS service account).
- **Explicitly Excluded Admin Operations:** Host provisioning, database schema migrations, and backup restores are strictly excluded from `learningctl` and confined to the out-of-band `lmsd-admin` CLI (`src/live_quiz/admin_cli.py`).

---

## 2. `.learning-workspace` Marker & Workspace Resolution

- Workspaces are resolved strictly via the nearest-ancestor `.learning-workspace` JSON file (`schemas/cli/workspace-marker.schema.json`).
- **`.git` is never an implicit workspace fallback:** Running a workspace-scoped command inside a Git repository without a `.learning-workspace` ancestor fails closed with `WORKSPACE_NOT_FOUND` (exit `9`).
- **Schema (`schema_version: 1`, `extra="forbid"`):**
  ```json
  {
    "schema_version": 1,
    "workspace_id": "ws-01j9x2",
    "name": "networking-study",
    "created_at": "2026-12-14T21:00:00Z"
  }
  ```
  - Required: `schema_version` (`1`), `workspace_id` (non-whitespace string).
  - Optional: `name`, `created_at` (ISO-8601 UTC timestamp, `YYYY-MM-DDTHH:MM:SS[.fff]Z`).
- **Idempotency & Fail-Closed Rules:**
  - `learningctl init` in a directory whose `.learning-workspace` already holds a `workspace_id` validly registered in `lmsd` succeeds idempotently without mutating the file.
  - A `.learning-workspace` containing an unknown or malformed `workspace_id` — or referencing a `workspace_id` registered at a different `root_path` (copied-marker safeguard returning structured recovery `details` in `src/live_quiz/services/core.py`) — fails closed with `UNREGISTERED_WORKSPACE_MARKER` (never overwriting or falling back to a parent marker).
  - `learningctl init` never silently creates or recreates a missing global DB (`NOT_PROVISIONED` / `MISSING_OR_LOCKED`).

---

## 3. Global JSON Envelope & Error Taxonomy

Every `learningctl --json` command emits a single JSON object with required `cli_schema_version: 1` and `ok` fields. Callers should ignore unknown additive fields and reject unsupported `cli_schema_version` values.

### Success Envelope (`exit 0`)
```json
{
  "cli_schema_version": 1,
  "ok": true,
  "command": "status",
  "data": {}
}
```

### Error Envelope (non-zero exit; `schemas/cli/cli-error.schema.json`)
```json
{
  "cli_schema_version": 1,
  "ok": false,
  "command": "status",
  "error": {
    "code": "NOT_PROVISIONED",
    "message": "Global LMS database is not provisioned on this host.",
    "details": null
  }
}
```

### Deterministic Exit Codes & Error Classes

| Error Code | Exit Code | Category | Meaning |
| :--- | :--- | :--- | :--- |
| `VALIDATION_ERROR` | `2` | Contract | Input JSON failed strict Pydantic (`extra="forbid"`, `strict=True`) or pair cross-validation. |
| `UNSUPPORTED_SCHEMA_VERSION` | `3` | Contract | Questionnaire/rubric/marker declared an unsupported `schema_version` (`!= 1`). |
| `UNREGISTERED_WORKSPACE_MARKER` | `4` | Workspace | `.learning-workspace` exists but is malformed, references an unknown `workspace_id`, or references a `workspace_id` registered at a different `root_path`. |
| `NOT_FOUND` | `5` | Domain | Referenced `assessment_id`, `attempt_id`, or `objective_id` does not exist. |
| `ACTIVE_SESSION_EXISTS` | `6` | Session | Another quiz attempt is already `ACTIVE` daemon-wide (max 1 `ACTIVE`). |
| `RUBRIC_ACCESS_BLOCKED` | `7` | Security Gate | Attempt is not terminal, or an `ACTIVE`/`PAUSED` attempt exists for that `assessment_id`. |
| `CONFLICT_EVALUATION_MISMATCH` | `8` | Evaluation | `evaluation` already exists for `attempt_id` with a different canonical digest (`AC-CON-07`). |
| `WORKSPACE_NOT_FOUND` | `9` | Workspace | Workspace-scoped command invoked with no `.learning-workspace` in any ancestor (`.git` never used). |
| `NOT_PROVISIONED` | `10` | DB / Daemon | Host provisioning has not initialized the global LMS DB / service. |
| `MISSING_OR_LOCKED` | `11` | DB / Daemon | Global DB file is missing or daemon socket/DB lock is unavailable. |
| `CORRUPT` | `12` | DB / Daemon | Global DB failed integrity checks or has a corrupted header. |
| `MIGRATION_REQUIRED` | `13` | DB / Daemon | DB schema is older than `lmsd`; requires out-of-band admin migration after verified backup. |
| `UNSUPPORTED_SCHEMA` | `14` | DB / Daemon | DB schema is newer than the installed `lmsd` version. |
| `INVALID_STATE_TRANSITION` | `15` | Lifecycle | Requested attempt or interaction state transition is invalid (e.g. mutating a terminal attempt or consolidating an unevaluated/abandoned interaction). |

---

## 4. Command Grammar Reference

### Global Flags & Socket Override
- **`--json`** — Emit a single JSON envelope (`cli_schema_version: 1`) on `stdout` for both success and error responses (including `argparse` validation errors).
- **`--socket-path <path>`** — Override the `lmsd` AF_UNIX socket path for a single invocation. Defaults to `$LIVE_QUIZ_SOCKET_PATH` when set and non-whitespace, otherwise `~/.local/state/live-quiz/lmsd.sock`. Ignored by offline `validate`. *(System-wide systemd deployments using `packaging/systemd/lmsd.socket` listen on `/run/live-quiz/lmsd.sock` with `SocketGroup=live-quiz` and mode `0660`; set `LIVE_QUIZ_SOCKET_PATH=/run/live-quiz/lmsd.sock` or pass `--socket-path /run/live-quiz/lmsd.sock` on those hosts.)*

### 4.1 Workspace & Initialization
- **`learningctl init [--name <name>] [--json]`**
  - Registers the current directory as a workspace in `lmsd` and writes `.learning-workspace` (idempotent if already validly registered).
- **`learningctl status [--all] [--include-abandoned] [--json]`**
  - Read-only snapshot (`schemas/cli/cli-status.schema.json`). Run once at `tutor` initialization (no polling).
  - Default scopes `paused_attempts` and `interactions` to the nearest-ancestor `.learning-workspace` (`scope: "workspace"`, `workspace_id` non-null; `active_attempt` reflects the single daemon-wide `ACTIVE` attempt even if started from another workspace). `--all` scopes across all workspaces (`scope: "all"`, `workspace_id: null`) and **MUST succeed even outside a `.learning-workspace` directory**.
  - `ABANDONED` interactions are hidden from both default `status` and `--all`; `--include-abandoned` is the explicit opt-in listing mode.
  - For each `OPEN` interaction, `lmsd` derives `sub_phase` (`awaiting_evaluation` when no `evaluation` row exists for `attempt_id`; `awaiting_debrief` once present) and surfaces nullable `deferred_at` without mutating the DB.

### 4.2 Global Curriculum Catalog & Contextual Observations
- **`learningctl catalog search [--query <text>] [--json]`**
  - Searches global competencies and learning objectives.
- **`learningctl catalog add-competency --title <title> [--description <text>] [--json]`**
  - Commits a new canonical competency to the global catalog.
- **`learningctl catalog add-objective --title <title> --evidence <text> [--competency-id <id> ...] [--json]`**
  - Commits a new canonical learning objective with M:N competency links.
- **`learningctl observe --objective-id <id> --kind <INTRODUCED|EXPLORED|PRACTICED> [--note <text>] [--json]`**
  - Appends an independent contextual learning observation during regular tutoring dialogues (never creates a mastery record).

### 4.3 Offline Validation & Atomic Assessment Registration
- **`learningctl validate --questionnaire <path> [--rubric <path>] [--json]`**
  - **Offline** (zero `lmsd` or DB access). Runs strict Pydantic validation (`schemas/questionnaire.schema.json`, `schemas/rubric.schema.json`), pair cross-validation (`validate_pair`) when `--rubric` is provided, and outputs the optional stdlib SHA-256 `audit_fingerprint`.
- **`learningctl assessment register --questionnaire <path> --rubric <path> [--json]`**
  - Single atomic `BEGIN IMMEDIATE` transaction in `lmsd`: validates `(Q, R)`, verifies all `learning_objective_id`s exist in the global catalog, allocates a flat `assessment_id`, and commits `AVAILABLE` (rolling back on any failure).
- **`learningctl assessment list [--all] [--json]`**
  - Lists immutable `AVAILABLE` assessments (workspace-scoped by default, or all workspaces with `--all`).

### 4.4 Quiz Sessions (Single Active Session)
- **`learningctl session start --assessment-id <id> [--json]`**
  - Creates an `ACTIVE` attempt, mints a single-use session capability token, and returns `attempt_id` plus the loopback launch URL. Fails closed with `ACTIVE_SESSION_EXISTS` if any attempt is already `ACTIVE`.
- **`learningctl session resume --attempt-id <id> [--json]`**
  - Transitions `PAUSED → ACTIVE`, mints a fresh single-use session capability token, and returns the new launch URL. Fails closed with `ACTIVE_SESSION_EXISTS` if another attempt is already `ACTIVE` (`AC-SEC-04`), or `INVALID_STATE_TRANSITION` if the attempt is not `PAUSED`.
- **`learningctl session pause --attempt-id <id> [--json]`**
  - Commits elapsed monotonic time, transitions `ACTIVE → PAUSED`, and immediately invalidates the active session token.
- **`learningctl session close-early --attempt-id <id> [--json]`**
  - Commits terminal `CLOSED_EARLY`, invalidates the session token, and opens the `1:1` `OPEN` post-attempt interaction.

### 4.5 Context-Isolated Evaluation (`quiz-evaluator`)
- **`learningctl evaluate fetch --attempt-id <id> [--json]`**
  - Server-side UDS rubric state gate: returns `(rubric, attempt)` **only** when `attempt_id` is terminal and **zero** `ACTIVE` or `PAUSED` attempts exist for that `assessment_id`; otherwise fails closed with `RUBRIC_ACCESS_BLOCKED`.
- **`learningctl evaluate submit --attempt-id <id> --evaluation <path|-> [--json]`**
  - Validates the `evaluation` payload (`schemas/evaluation.schema.json`), enforces `1:1` uniqueness per `attempt_id`, succeeds idempotently on an identical retry (`evaluations_equal`), and fails closed with `CONFLICT_EVALUATION_MISMATCH` on a conflicting payload.

### 4.6 Post-Attempt Interaction Lifecycle & Debrief
- **`learningctl interaction show --attempt-id <id> [--json]`**
  - Read-only debrief view (`schemas/cli/interaction-detail.schema.json`) returning the interaction summary, latest structured `DebriefCheckpoint` (if any), and persisted `evaluation` (if present). Used by `tutor` to start or resume a Socratic debrief.
- **`learningctl interaction defer --attempt-id <id> [--json]`**
  - Sets `deferred_at` on an `OPEN` interaction while keeping its persisted disposition `OPEN`.
- **`learningctl interaction checkpoint --attempt-id <id> --stage <OVERVIEW|REFLECTION|CONSOLIDATION> --summary <text> [--open-probe <text> ...] [--json]`**
  - Persists a lightweight structured debrief checkpoint (`schemas/cli/debrief-checkpoint.schema.json`)—never full chat transcripts.
- **`learningctl interaction abandon --attempt-id <id> [--reason <text>] [--json]`**
  - Transitions an `OPEN` interaction (in either `awaiting_evaluation` or `awaiting_debrief`) to reversible `ABANDONED`, retaining payloads without auto-revival.
  - In schema v1, `--reason` is validated as non-empty text and echoed transiently in the immediate response only; it is not persisted on the `interactions` table and is not returned by subsequent `show` or `status --include-abandoned` calls.
- **`learningctl interaction reopen --attempt-id <id> [--json]`**
  - Explicit learner revival transitioning `ABANDONED → OPEN`.
- **`learningctl interaction consolidate --attempt-id <id> [--observations <path|->] [--json]`**
  - Atomically commits `CONSOLIDATED` mastery records (and optional structured contextual observations validated against `schemas/cli/observations.schema.json`) in one `BEGIN IMMEDIATE` transaction (`schemas/cli/consolidation-result.schema.json`).
  - **Idempotent Success (`exit 0`):** Duplicate consolidation calls hit `UNIQUE(attempt_id)` and return `exit 0` with `CliSuccessEnvelope` containing `ConsolidationResult(status="ALREADY_CONSOLIDATED")` (zero duplicate mastery rows). Attempting to consolidate an unevaluated or `ABANDONED` interaction fails closed with `INVALID_STATE_TRANSITION`.

### 4.7 Mastery Queries & Optional Read-Only Export
- **`learningctl mastery [--objective-id <id>] [--all] [--json]`**
  - Queries longitudinal mastery exclusively from `CONSOLIDATED` canonical records (zero rows from `OPEN` or `ABANDONED`).
- **`learningctl export --attempt-id <id> [--include-evaluation] [--json]`**
  - Read-only JSON export of a persisted `attempt` (and optional `evaluation`) from `lmsd`; never an execution handoff.

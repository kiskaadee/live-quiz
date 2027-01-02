# live-quiz

Unified local LMS (`lmsd` + `learningctl` + bundled SPA) and portable AI assessment skills.

> **Status:** Early Alpha (M1 & M2 Complete). Architecture specs, ADRs, strict Pydantic v2 contracts (`DEF-01` / `DEF-04`), exported JSON Schemas, the unified SQLite persistence store (`src/live_quiz/store/`, [PR #8](https://github.com/kiskaadee/live-quiz/pull/8)), private UDS IPC and core CLI ([PR #11](https://github.com/kiskaadee/live-quiz/pull/11)), subprocess E2E and GitHub Actions CI ([PR #13](https://github.com/kiskaadee/live-quiz/pull/13)), session lifecycle, monotonic timing, and UDS rubric gating ([PR #14](https://github.com/kiskaadee/live-quiz/pull/14)), debrief interactions, reversible abandonment, atomic consolidation, mastery queries, and rubric-free export ([PR #15](https://github.com/kiskaadee/live-quiz/pull/15)), the hardened loopback FastAPI server, offline Vite SPA, and Playwright browser E2E suite ([PR #16](https://github.com/kiskaadee/live-quiz/pull/16)), the out-of-band `lmsd-admin` operator CLI and verified atomic `restore_db` ([PR #21](https://github.com/kiskaadee/live-quiz/pull/21)), hardened `packaging/systemd/` socket/service/timer templates, backup retention pruning (`--keep`), systemd `LISTEN_FDS` socket activation, and active-session-guarded `--idle-timeout-s` ([PR #22](https://github.com/kiskaadee/live-quiz/pull/22)), and the wheel build smoke suite and Linux/NixOS host deployment runbook ([PR #23](https://github.com/kiskaadee/live-quiz/pull/23)) are implemented on `main`. Portable reference skills (`M3`, Issue [#7](https://github.com/kiskaadee/live-quiz/issues/7)) are next on the [GitHub Milestones](https://github.com/kiskaadee/live-quiz/milestones) roadmap.

## Overview

Conversational AI tutoring drifts during freeform chat—each turn mutates context and weakens assessment consistency. `live-quiz` separates **pedagogical authoring, grading, and debriefing** (portable AI agent skills) from **assessment persistence, timing, blind-pass delivery, and longitudinal mastery tracking** (an AI-agnostic local LMS backed by a single SQLite database).

The repository houses two decoupled products:

1. **Unified Local LMS (`src/live_quiz/`):**
   - **`lmsd`:** Local daemon running under a dedicated OS service account (`0600` stdlib `sqlite3` database, WAL mode, `PRAGMA foreign_keys = ON`), private Unix domain socket (UDS) IPC with a rubric state gate, systemd `LISTEN_FDS` socket activation, active-session-guarded idle exit (`--idle-timeout-s`), token-gated loopback HTTP server (`127.0.0.1` / `::1`), offline Vite (React + TypeScript) SPA, and off-event-loop verified online backups.
   - **`lmsd-admin`:** Out-of-band operator CLI (`provision`, `health`, `migrate`, `backup --keep`, `restore --pre-restore-backup-dir`) strictly separated from agent-facing `learningctl`.
   - **`learningctl`:** Narrow agent-facing CLI communicating with `lmsd` over UDS IPC (`--json`), plus standalone offline `validate` for checking `(questionnaire.json, rubric.json)` pairs with zero daemon or database access.
2. **Portable Reference Skills (`skills/`, planned):** Four markdown agent skills (`learning-objectives`, `quiz-designer`, `quiz-evaluator`, `tutor`) targeting the black-box `learningctl --json` contract.

## Architecture

```mermaid
flowchart LR
    Skills["skills/ (planned)\nLO · Designer · Evaluator · Tutor"] -->|"learningctl --json"| IPC["Private UDS IPC\n(rubric state gate)"]
    Skills -.->|"offline validate"| Val["Pydantic strict=True\nextra=forbid"]
    IPC --> Daemon["lmsd Daemon"]
    Daemon --> DB[("Single SQLite DB\nWAL · 0600 · FKs ON")]
    Admin["lmsd-admin (out-of-band)"] -.->|"provision · migrate · backup · restore"| DB
    Daemon -->|"Public Q DTOs only\nloopback HTTP + token"| SPA["Offline Browser SPA"]
```

### Hard Architectural Boundaries

- **CLI Isolation:** `learningctl` never provisions or migrates the SQLite database and never accesses `sqlite3`, `live_quiz.store`, or `live_quiz.admin_cli` directly (database administration lives exclusively in `lmsd-admin`).
- **Blind-Pass & Rubric Isolation:** Loopback HTTP routes in `lmsd` bind strictly to `127.0.0.1` / `::1` and never expose `rubric.json`, grading logic, or cross-assessment data. Rubric retrieval over UDS requires a terminal `attempt_id` with no active or paused attempt for that assessment.
- **AI-Agnostic Core:** `src/live_quiz/` contains zero LLM provider SDK imports, prompt templates, or standalone `--questionnaire <path> --output <path>` execution paths.
- **Strict Contracts:** All data models use Pydantic v2 with `strict=True`, `extra="forbid"`, and `frozen=True`.

## Repository Layout

```text
src/live_quiz/
  admin_cli.py      # lmsd-admin out-of-band operator CLI (provision, health, migrate, backup, restore)
  cli.py            # learningctl CLI (init, status, validate, catalog, observe, assessment, session, evaluate, interaction, mastery, export)
  daemon.py         # lmsd daemon (startup checks, reconcile, checkpoint loop, LISTEN_FDS activation, --idle-timeout-s guard, UDS & loopback HTTP)
  http/             # Hardened loopback FastAPI app (Host/Origin/CSP middleware, bootstrap cookie, public DTO routes)
  ipc/              # Private AF_UNIX length-prefixed JSON IPC protocol, server, and client
  schemas/          # Strict Pydantic v2 contracts and JSON Schema export
  services/         # Core daemon services (workspaces, catalog, observe, assessment, session, evaluation, interaction, mastery, export)
  store/            # Unified SQLite store, queries, migrations, health checks, reconcile, verified backups, restore, and prune_backups retention
packaging/
  README.md         # Linux/NixOS host install guide and operator runbook
  systemd/          # Hardened systemd socket, service, and daily backup timer templates
web/                # Offline Vite + React + TypeScript quiz SPA (builds into src/live_quiz/web/dist/)
schemas/            # Exported JSON Schemas (assessment contracts + schemas/cli/)
docs/
  architecture.md           # Full system architecture specification
  acceptance-framework.md   # Falsifiable acceptance criteria (AC-*)
  learningctl.md            # Black-box CLI contract specification
  decisions/                # ADRs (0003-0005, 0008-0012 active)
planning/           # Issue planning ledgers and follow-through notes
tests/              # Contract, schema, store, IPC, service, daemon, and CLI test suite
AGENTS.md           # Project tracking and engineering contract
```

## Development & Verification

Requires **Python 3.11+**, [`uv`](https://docs.astral.sh/uv/), and **Linux** (primary target; **WSL2 with systemd** recommended on Windows to preserve POSIX UID isolation, UDS IPC, and systemd units). On **NixOS**, run `nix develop` to enter a shell with `python311`, `uv`, `nodejs_22`, and the Chromium shared libraries on `LD_LIBRARY_PATH` so `uv run playwright install chromium` and browser E2E tests work without FHS `/lib`.

```bash
# Install dependencies (including dev tools)
uv sync

# Build the offline quiz SPA into src/live_quiz/web/dist/ (required for browser E2E)
npm --prefix web ci && npm --prefix web run build

# Run the quality gates (full test suite, matching CI)
uv run pytest
uv run ruff check .
uv run pyright

# Optional pytest subsets for faster local iteration
uv run pytest -m "not e2e"  # unit and integration tests only
uv run pytest -m e2e        # subprocess and headless browser E2E tests only
```

`pyproject.toml` exposes the `lmsd`, `lmsd-admin`, and `learningctl` console scripts covering daemon lifecycle, out-of-band SQLite administration (`provision`, `health`, `migrate`, `backup`, `restore`), workspace, catalog, observation, offline validation, assessment registration/listing, session timing, evaluation rubric gating, debrief interactions, consolidation, mastery queries, rubric-free export, and loopback HTTP/SPA quiz delivery (host deployment and operator runbook live in [packaging/README.md](packaging/README.md); `skills/` follows in `M3`).

## Documentation

- [Architecture Specification](docs/architecture.md)
- [Decision Index (ADRs)](docs/decisions/README.md)
- [Acceptance Criteria Framework](docs/acceptance-framework.md)
- [CLI Contract (`learningctl`)](docs/learningctl.md)
- [Exported JSON Schemas](schemas/)
- [Host Deployment & Operator Runbook](packaging/README.md)
- [Milestones & Roadmap (GitHub)](https://github.com/kiskaadee/live-quiz/milestones)
- [Engineering & Tracking Contract](AGENTS.md)

## License

Released into the public domain under [The Unlicense](LICENSE).

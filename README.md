# live-quiz

Unified local LMS (`lmsd` + `learningctl` + bundled SPA) and portable AI assessment skills.

> **Status:** Early Alpha (Milestone 1 Complete). Architecture specs, ADRs, strict Pydantic v2 contracts (`DEF-01` / `DEF-04`), exported JSON Schemas, the unified SQLite persistence store (`src/live_quiz/store/`, [PR #8](https://github.com/kiskaadee/live-quiz/pull/8)), private UDS IPC and core CLI ([PR #11](https://github.com/kiskaadee/live-quiz/pull/11)), subprocess E2E and GitHub Actions CI ([PR #13](https://github.com/kiskaadee/live-quiz/pull/13)), session lifecycle, monotonic timing, and UDS rubric gating ([PR #14](https://github.com/kiskaadee/live-quiz/pull/14)), debrief interactions, reversible abandonment, atomic consolidation, mastery queries, and rubric-free export ([PR #15](https://github.com/kiskaadee/live-quiz/pull/15)), and the hardened loopback FastAPI server, offline Vite SPA, and Playwright browser E2E suite ([PR #16](https://github.com/kiskaadee/live-quiz/pull/16)) are implemented on `main`. Systemd packaging (`M2`) and `skills/` (`M3`) are next on the roadmap.

## Overview

Conversational AI tutoring drifts during freeform chat—each turn mutates context and weakens assessment consistency. `live-quiz` separates **pedagogical authoring, grading, and debriefing** (portable AI agent skills) from **assessment persistence, timing, blind-pass delivery, and longitudinal mastery tracking** (an AI-agnostic local LMS backed by a single SQLite database).

The repository houses two decoupled products:

1. **Unified Local LMS (`src/live_quiz/`):**
   - **`lmsd`:** Local daemon running under a dedicated OS service account (`0600` stdlib `sqlite3` database, WAL mode, `PRAGMA foreign_keys = ON`), private Unix domain socket (UDS) IPC with a rubric state gate, token-gated loopback HTTP server (`127.0.0.1` / `::1`), offline Vite Plus (`vp`) SPA, and off-event-loop verified online backups.
   - **`learningctl`:** Narrow agent-facing CLI communicating with `lmsd` over UDS IPC (`--json`), plus standalone offline `validate` for checking `(questionnaire.json, rubric.json)` pairs with zero daemon or database access.
2. **Portable Reference Skills (`skills/`, planned):** Four markdown agent skills (`learning-objectives`, `quiz-designer`, `quiz-evaluator`, `tutor`) targeting the black-box `learningctl --json` contract.

## Architecture

```mermaid
flowchart LR
    Skills["skills/ (planned)\nLO · Designer · Evaluator · Tutor"] -->|"learningctl --json"| IPC["Private UDS IPC\n(rubric state gate)"]
    Skills -.->|"offline validate"| Val["Pydantic strict=True\nextra=forbid"]
    IPC --> Daemon["lmsd Daemon"]
    Daemon --> DB[("Single SQLite DB\nWAL · 0600 · FKs ON")]
    Daemon -->|"Public Q DTOs only\nloopback HTTP + token"| SPA["Offline Browser SPA"]
```

### Hard Architectural Boundaries

- **CLI Isolation:** `learningctl` never provisions or migrates the SQLite database and never accesses `sqlite3` directly.
- **Blind-Pass & Rubric Isolation:** Loopback HTTP routes in `lmsd` bind strictly to `127.0.0.1` / `::1` and never expose `rubric.json`, grading logic, or cross-assessment data. Rubric retrieval over UDS requires a terminal `attempt_id` with no active or paused attempt for that assessment.
- **AI-Agnostic Core:** `src/live_quiz/` contains zero LLM provider SDK imports, prompt templates, or standalone `--questionnaire <path> --output <path>` execution paths.
- **Strict Contracts:** All data models use Pydantic v2 with `strict=True`, `extra="forbid"`, and `frozen=True`.

## Repository Layout

```text
src/live_quiz/
  cli.py            # learningctl CLI (init, status, validate, catalog, observe, assessment, session, evaluate, interaction, mastery, export)
  daemon.py         # lmsd daemon (startup checks, reconcile, checkpoint loop, private UDS & loopback HTTP servers)
  http/             # Hardened loopback FastAPI app (Host/Origin/CSP middleware, bootstrap cookie, public DTO routes)
  ipc/              # Private AF_UNIX length-prefixed JSON IPC protocol, server, and client
  schemas/          # Strict Pydantic v2 contracts and JSON Schema export
  services/         # Core daemon services (workspaces, catalog, observe, assessment, session, evaluation, interaction, mastery, export)
  store/            # Unified SQLite store, queries, migrations, health checks, reconcile, backups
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

Requires **Python 3.11+**, [`uv`](https://docs.astral.sh/uv/), and **Linux** (primary target; **WSL2 with systemd** recommended on Windows to preserve POSIX UID isolation, UDS IPC, and systemd units).

```bash
# Install dependencies (including dev tools)
uv sync

# Build the offline quiz SPA into src/live_quiz/web/dist/ (required for browser E2E)
npm --prefix web ci && npm --prefix web run build

# Run the quality gates
uv run pytest
uv run ruff check .
uv run pyright
```

`pyproject.toml` exposes the `lmsd` and `learningctl` console scripts covering daemon lifecycle, workspace, catalog, observation, offline validation, assessment registration/listing, session timing, evaluation rubric gating, debrief interactions, consolidation, mastery queries, rubric-free export, and loopback HTTP/SPA quiz delivery (systemd packaging is planned in `M2` and `skills/` in `M3`).

## Documentation

- [Architecture Specification](docs/architecture.md)
- [Decision Index (ADRs)](docs/decisions/README.md)
- [Acceptance Criteria Framework](docs/acceptance-framework.md)
- [CLI Contract (`learningctl`)](docs/learningctl.md)
- [Exported JSON Schemas](schemas/)
- [Engineering & Tracking Contract](AGENTS.md)

## License

Released into the public domain under [The Unlicense](LICENSE).

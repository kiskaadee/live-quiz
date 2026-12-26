# live-quiz

Unified local LMS (`lmsd` + `learningctl` + bundled SPA) and portable AI assessment skills.

> **Status:** Early Alpha. Architecture specs, ADRs, strict Pydantic v2 contracts (`DEF-01` / `DEF-04`), exported JSON Schemas, the unified SQLite persistence store (`src/live_quiz/store/`, [PR #8](https://github.com/kiskaadee/live-quiz/pull/8)), and the private UDS IPC layer, core services, `lmsd` daemon skeleton, and `learningctl` CLI (`init`, `status`, offline `validate`, `catalog`, `observe`, `assessment register`/`list`; [PR #11](https://github.com/kiskaadee/live-quiz/pull/11)) are implemented on `main`. Session lifecycle and rubric gating (`#3`), debrief interactions/mastery/export (`#4`), the FastAPI loopback server and offline SPA (`#5`), systemd packaging (`M2`), and `skills/` (`M3`) are next on the roadmap.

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
    Daemon -->|"Public Q DTOs only\nloopback HTTP + token"| SPA["Offline Browser SPA\n(planned)"]
```

### Hard Architectural Boundaries

- **CLI Isolation:** `learningctl` never provisions or migrates the SQLite database and never accesses `sqlite3` directly.
- **Blind-Pass & Rubric Isolation:** Loopback HTTP routes in `lmsd` bind strictly to `127.0.0.1` / `::1` and never expose `rubric.json`, grading logic, or cross-assessment data. Rubric retrieval over UDS requires a terminal `attempt_id` with no active or paused attempt for that assessment.
- **AI-Agnostic Core:** `src/live_quiz/` contains zero LLM provider SDK imports, prompt templates, or standalone `--questionnaire <path> --output <path>` execution paths.
- **Strict Contracts:** All data models use Pydantic v2 with `strict=True`, `extra="forbid"`, and `frozen=True`.

## Repository Layout

```text
src/live_quiz/
  cli.py            # learningctl CLI (init, status, validate, catalog, observe, assessment)
  daemon.py         # lmsd daemon skeleton (startup checks, reconcile, private UDS server)
  ipc/              # Private AF_UNIX length-prefixed JSON IPC protocol, server, and client
  schemas/          # Strict Pydantic v2 contracts and JSON Schema export
  services/         # Core daemon service handlers (workspaces, catalog, observe, register)
  store/            # Unified SQLite store, queries, migrations, health checks, reconcile, backups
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

# Run the quality gates
uv run pytest
uv run ruff check .
uv run pyright
```

`pyproject.toml` exposes the `lmsd` and `learningctl` console scripts (currently covering daemon lifecycle, workspace, catalog, observation, offline validation, and assessment registration/listing; session, evaluation, debrief, and HTTP/SPA features are planned in `#3`–`#5`).

## Documentation

- [Architecture Specification](docs/architecture.md)
- [Decision Index (ADRs)](docs/decisions/README.md)
- [Acceptance Criteria Framework](docs/acceptance-framework.md)
- [CLI Contract (`learningctl`)](docs/learningctl.md)
- [Exported JSON Schemas](schemas/)
- [Engineering & Tracking Contract](AGENTS.md)

## License

Released into the public domain under [The Unlicense](LICENSE).

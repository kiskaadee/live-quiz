# AGENTS.md — `live-quiz` Planning & Engineering Contract

## Project Tracking

- **Forge:** GitHub (`kiskaadee/live-quiz`)
- **Projects v2 Board:** `project_number: 6`
- **Canonical Board Columns (`Status`):**
  1. `Backlog`
  2. `Ready`
  3. `Work in Progress`
  4. `Review`
  5. `Completed`

All live issue state, milestone sequencing, and card transitions live on GitHub Issues, Milestones, and Projects v2 (`project_number: 6`). Resolve GraphQL Node IDs dynamically via `gh api`; never hardcode Node IDs or rotating sprint state in this file.

## Repository Architecture & Canonical Specifications

This repository houses two cooperating products:
1. **Unified Local LMS (`src/live_quiz/`):** Single `lmsd` daemon (stdlib `sqlite3` persistence + private UDS IPC + loopback FastAPI HTTP server + bundled offline Vite SPA), out-of-band `lmsd-admin` operator CLI, narrow `learningctl` CLI (plus offline `validate`), and hardened systemd unit templates in `packaging/systemd/`.
2. **Portable Reference Skills (`skills/`):** Agent skills (`learning-objectives`, `quiz-designer`, `quiz-evaluator`, `tutor`) targeting `learningctl --json`.

Authoritative design & verification references:
- Architecture overview: `docs/architecture.md`
- Active ADRs: `docs/decisions/README.md` (`0003`–`0005`, `0008`–`0012`)
- Falsifiable acceptance criteria: `docs/acceptance-framework.md`
- Black-box CLI contract: `docs/learningctl.md`
- Exported JSON Schemas: `schemas/` and `schemas/cli/`

## Engineering & Verification Standards

- **Toolchain:** Python 3.11+ managed via `uv`; strict Pydantic v2 contracts (`strict=True`, `extra="forbid"`, `frozen=True`).
- **Quality Gates (must pass before commit/PR):**
  - `uv run pytest`
  - `uv run ruff check .`
  - `uv run pyright`
- **Hard Architectural Boundaries:**
  - `learningctl` never provisions or migrates the global SQLite database and never accesses `sqlite3`, `live_quiz.store`, or `live_quiz.admin_cli` directly (except offline `validate`, which touches zero DB/UDS state; guarded by `tests/test_store_admin.py`).
  - HTTP routes in `lmsd` bind strictly to loopback (`127.0.0.1` / `::1`) and never expose `rubric.json`, grading logic, or cross-assessment data.
  - Zero LLM provider SDK imports, prompt templates, or standalone `--questionnaire <path> --output <path>` execution paths inside `src/live_quiz/`.

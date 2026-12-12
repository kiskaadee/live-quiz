# ADR-0008: Two-Product Repository Architecture

- Status: Accepted (Amended 2026-12-12)
- Date: 2026-11-10

## Context
Initial designs conflated the assessment runtime with a specific AI agent harness (Antigravity), personal tutoring prompt rules (`learning-contract.md`), and a centralized personal note vault. An intermediate design split the runtime into separate `live-quiz` and `learning-registry` products, which introduced cross-process subprocess handshakes, temporary file materialization, and intermediate filesystem staging complexity. Those runtime responsibilities were collapsed into a single unified local LMS while preserving clean separation between the AI-agnostic LMS software and portable agent skills.

## Decision
Structure the repository as two decoupled, independently consumable products:
1. **The Unified Local LMS (`lmsd` daemon + `learningctl` CLI + bundled SPA + offline `validate`):** An AI-agnostic local assessment and SQLite learning-registry system. It knows nothing about AI prompts, LLM providers, or specific agent harnesses, and exposes a narrow black-box CLI (`learningctl`) over UDS IPC alongside a static token-gated loopback HTTP surface for the learner browser SPA ([ADR-0010](./0010-unified-local-lms-service.md)).
2. **The Reference Skills Collection (`skills/`):** Portable markdown agent skills demonstrating how any AI environment can compose objective design, assessment authoring, context-isolated evaluation, and Socratic debriefing strictly through `learningctl` ([ADR-0009](./0009-modular-portable-reference-skills.md)).

Additionally:
- **Retirement of External Note-Vault Persistence:** Formally eliminate mandatory generation of Markdown journals or notes into an external personal note vault. The assessment debrief is a cognitive consolidation event persisted structurally in the LMS; durable technical documentation belongs selectively in the active project repository according to that project's conventions.
- **Sovereign Personal Skills:** Personal skills maintained outside this repository remain private compositions that invoke `learningctl` without polluting the public repository.

## Alternatives Considered
- **Three-Component Decoupled Monorepo (`live-quiz` + `learning-registry` + `skills/`):** Rejected. Maintaining two separate Python products forced duplicated hashing, temporary `questionnaire.json` materialization, subprocess readiness handshakes, cross-process `flock` inspection, and intermediate filesystem staging without proportional security benefit under a single-learner local threat model.
- **Monolithic Agent Tooling Repo:** Rejected. Embedding personal tutoring prompt rules and vault habits into the LMS prevents public distribution and forces non-standard conventions on peers.
- **Pure LMS Without Reference Skills:** Rejected. Leaves the LMS without an accessible, portable reference for AI-assisted authoring, evaluation, and debriefing.

## Consequences
- **Positive:** Single cohesive LMS codebase (stdlib `sqlite3`, zero cross-process plumbing); clean separation between AI-agnostic LMS software and portable agent skills; public reusability without private vault dependencies.
- **Negative / Trade-offs:** Requires maintaining clear internal module boundaries inside the LMS (e.g. route/DTO isolation for [ADR-0004](./0004-questionnaire-rubric-separation.md)) and keeping reference skills strictly decoupled from private agent profiles.

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0009: Modular, Portable Reference Skills Collection](./0009-modular-portable-reference-skills.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)

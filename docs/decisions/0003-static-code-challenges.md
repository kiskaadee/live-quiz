# ADR-0003: Static Code Challenges Without Runtime Execution

- Status: Accepted (Amended 2026-12-12 for Unified Local LMS terminology)
- Date: 2026-11-10

## Context
Code exercises (completion, refactoring, bug-fixing) are critical for measuring engineering understanding. We needed to decide whether the unified local LMS (`lmsd` + browser SPA) should execute code locally and run test suites, or collect code purely as structured text artifacts.

## Decision
Treat all code challenges in the LMS strictly as static text artifacts. The browser SPA provides a rich, syntax-highlighted code editor (e.g. CodeMirror) with read-only context and editable buffers, but there is no "Run" button, local test runner, or subshell code execution in `lmsd` or the SPA. Code submissions are evaluated post-hoc by `quiz-evaluator` against the frozen rubric.

## Alternatives Considered
- **Local Code Execution Sandbox in the LMS:** Rejected. Introduces substantial security attack surfaces, language runtime dependencies, and complex test-runner orchestration. Crucially, running tests locally provides immediate feedback, turning a blind-pass assessment into an interactive trial-and-error debugging session.

## Consequences
- **Positive:** Keeps `lmsd` and the SPA lightweight and secure; preserves the pedagogical invariant of a single blind pass measuring unassisted reasoning; eliminates language-runtime execution dependencies on the host machine.
- **Negative / Trade-offs:** Cannot verify dynamic runtime behavior, performance benchmarks, or edge-case execution directly during the quiz; relies on the post-hoc evaluator to analyze code logic statically.

## Related Decisions
- [ADR-0004: Questionnaire and Rubric Isolation](./0004-questionnaire-rubric-separation.md)
- [ADR-0010: Unified Local LMS Service, Security Boundary & Offline Validation](./0010-unified-local-lms-service.md)

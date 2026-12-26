"""SQLite connection configuration and v1 DDL for the unified lmsd persistence store."""

from __future__ import annotations

import sqlite3

CURRENT_SCHEMA_VERSION: int = 1

SCHEMA_V1_TABLES: frozenset[str] = frozenset(
    {
        "competencies",
        "objectives",
        "competency_objectives",
        "workspaces",
        "assessments",
        "assessment_objectives",
        "attempts",
        "attempt_responses",
        "evaluations",
        "debrief_checkpoints",
        "interactions",
        "consolidated_interactions",
        "consolidated_objective_evidence",
        "observations",
    }
)


def configure_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Configure SQLite connection pragmas for lmsd persistence.

    Enables foreign-key enforcement, requests WAL journal mode (file-backed DBs
    persist ``wal`` while ``:memory:`` DBs remain ``memory``), and sets a
    5000 ms busy timeout.
    """
    # Why: SQLite disables foreign-key checks per connection by default; enforcing them
    # at connection setup guarantees relational integrity across all queries and writes.
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


SCHEMA_V1_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS competencies (
        competency_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS objectives (
        objective_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS competency_objectives (
        competency_id TEXT NOT NULL REFERENCES competencies(competency_id) ON DELETE CASCADE,
        objective_id TEXT NOT NULL REFERENCES objectives(objective_id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        PRIMARY KEY (competency_id, objective_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workspaces (
        workspace_id TEXT PRIMARY KEY,
        root_path TEXT NOT NULL UNIQUE,
        label TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    # Why: UNIQUE(assessment_id, workspace_id) enables composite FKs in attempts and
    # consolidated_interactions to enforce cross-table workspace alignment.
    # Because two-phase registration was eliminated (ADR-0011), row existence in
    # assessments encodes AVAILABLE; no single-value status column is stored in v1.
    """
    CREATE TABLE IF NOT EXISTS assessments (
        assessment_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
        schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
        questionnaire_json TEXT NOT NULL,
        rubric_json TEXT NOT NULL,
        questionnaire_sha256 TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (assessment_id, workspace_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assessment_objectives (
        assessment_id TEXT NOT NULL REFERENCES assessments(assessment_id) ON DELETE CASCADE,
        objective_id TEXT NOT NULL REFERENCES objectives(objective_id),
        PRIMARY KEY (assessment_id, objective_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attempts (
        attempt_id TEXT PRIMARY KEY,
        assessment_id TEXT NOT NULL REFERENCES assessments(assessment_id),
        workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
        schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
        status TEXT NOT NULL CHECK (
            status IN ('ACTIVE', 'PAUSED', 'COMPLETED', 'CLOSED_EARLY', 'TIMED_OUT')
        ),
        accumulated_active_ns INTEGER NOT NULL CHECK (accumulated_active_ns >= 0),
        time_limit_ns INTEGER CHECK (time_limit_ns IS NULL OR time_limit_ns > 0),
        wall_clock_duration_ns INTEGER NOT NULL CHECK (wall_clock_duration_ns >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        terminated_at TEXT,
        FOREIGN KEY (assessment_id, workspace_id)
            REFERENCES assessments(assessment_id, workspace_id),
        UNIQUE (attempt_id, assessment_id),
        UNIQUE (attempt_id, assessment_id, workspace_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS attempt_responses (
        attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id) ON DELETE CASCADE,
        question_id TEXT NOT NULL,
        response_status TEXT NOT NULL CHECK (
            response_status IN ('SUBMITTED', 'DRAFT', 'UNANSWERED')
        ),
        payload_json TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (attempt_id, question_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS evaluations (
        evaluation_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(attempt_id),
        assessment_id TEXT NOT NULL REFERENCES assessments(assessment_id),
        evaluation_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (attempt_id, assessment_id)
            REFERENCES attempts(attempt_id, assessment_id),
        UNIQUE (evaluation_id, attempt_id, assessment_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS debrief_checkpoints (
        attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE CASCADE,
        stage TEXT NOT NULL CHECK (stage IN ('OVERVIEW', 'REFLECTION', 'CONSOLIDATION')),
        summary TEXT NOT NULL,
        open_probes_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS interactions (
        interaction_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(attempt_id),
        disposition TEXT NOT NULL CHECK (
            disposition IN ('OPEN', 'CONSOLIDATED', 'ABANDONED')
        ),
        deferred_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (interaction_id, attempt_id)
    )
    """,
    # Why: Composite FKs enforce 4-way relational integrity across interaction, attempt,
    # assessment, workspace, and evaluation; UNIQUE(attempt_id) enforces consolidation idempotency.
    """
    CREATE TABLE IF NOT EXISTS consolidated_interactions (
        consolidation_id TEXT PRIMARY KEY,
        interaction_id TEXT NOT NULL REFERENCES interactions(interaction_id),
        attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(attempt_id),
        assessment_id TEXT NOT NULL REFERENCES assessments(assessment_id),
        workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
        evaluation_id TEXT NOT NULL REFERENCES evaluations(evaluation_id),
        consolidated_at TEXT NOT NULL,
        FOREIGN KEY (interaction_id, attempt_id)
            REFERENCES interactions(interaction_id, attempt_id),
        FOREIGN KEY (attempt_id, assessment_id, workspace_id)
            REFERENCES attempts(attempt_id, assessment_id, workspace_id),
        FOREIGN KEY (evaluation_id, attempt_id, assessment_id)
            REFERENCES evaluations(evaluation_id, attempt_id, assessment_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS consolidated_objective_evidence (
        evidence_id TEXT PRIMARY KEY,
        consolidation_id TEXT NOT NULL
            REFERENCES consolidated_interactions(consolidation_id) ON DELETE CASCADE,
        objective_id TEXT NOT NULL REFERENCES objectives(objective_id),
        attainment TEXT NOT NULL CHECK (
            attainment IN ('COMPLETE', 'PARTIAL', 'INSUFFICIENT', 'NO_EVIDENCE')
        ),
        rationale TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (consolidation_id, objective_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS observations (
        observation_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
        objective_id TEXT NOT NULL REFERENCES objectives(objective_id),
        kind TEXT NOT NULL CHECK (kind IN ('INTRODUCED', 'EXPLORED', 'PRACTICED')),
        note TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_assessments_workspace ON assessments(workspace_id)",
    "CREATE INDEX IF NOT EXISTS idx_attempts_workspace_status ON attempts(workspace_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_interactions_disposition ON interactions(disposition)",
    (
        "CREATE INDEX IF NOT EXISTS idx_observations_workspace_obj "
        "ON observations(workspace_id, objective_id)"
    ),
    # Why: AC-SEC-04 guarantees at most one ACTIVE attempt globally; enforcing
    # this via a partial unique index eliminates check-then-act concurrency races.
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_single_active "
        "ON attempts(status) WHERE status = 'ACTIVE'"
    ),
)

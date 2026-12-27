"""Parameterized SQLite query helpers for lmsd persistence."""

from __future__ import annotations

import sqlite3
from typing import Any


def _escape_like(term: str) -> str:
    """Escape SQL LIKE wildcard characters using backslash."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# --- Workspaces ---


def get_workspace_by_id(conn: sqlite3.Connection, workspace_id: str) -> dict[str, Any] | None:
    """Fetch a workspace row by its primary key, or None if missing."""
    row = conn.execute(
        """
        SELECT workspace_id, root_path, label, created_at
        FROM workspaces
        WHERE workspace_id = ?
        """,
        (workspace_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "workspace_id": str(row[0]),
        "root_path": str(row[1]),
        "label": str(row[2]),
        "created_at": str(row[3]),
    }


def get_workspace_by_root_path(conn: sqlite3.Connection, root_path: str) -> dict[str, Any] | None:
    """Fetch a workspace row by its unique root_path, or None if missing."""
    row = conn.execute(
        """
        SELECT workspace_id, root_path, label, created_at
        FROM workspaces
        WHERE root_path = ?
        """,
        (root_path,),
    ).fetchone()
    if row is None:
        return None
    return {
        "workspace_id": str(row[0]),
        "root_path": str(row[1]),
        "label": str(row[2]),
        "created_at": str(row[3]),
    }


def insert_workspace(
    conn: sqlite3.Connection,
    *,
    workspace_id: str,
    root_path: str,
    label: str,
    created_at: str,
) -> None:
    """Insert a new workspace row."""
    conn.execute(
        """
        INSERT INTO workspaces (workspace_id, root_path, label, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (workspace_id, root_path, label, created_at),
    )


# --- Competencies & Objectives ---


def get_competency_by_id(conn: sqlite3.Connection, competency_id: str) -> dict[str, Any] | None:
    """Fetch a competency row by its primary key, or None if missing."""
    row = conn.execute(
        """
        SELECT competency_id, title, description, created_at
        FROM competencies
        WHERE competency_id = ?
        """,
        (competency_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "competency_id": str(row[0]),
        "title": str(row[1]),
        "description": str(row[2]),
        "created_at": str(row[3]),
    }


def get_objective_by_id(conn: sqlite3.Connection, objective_id: str) -> dict[str, Any] | None:
    """Fetch an objective row by its primary key, or None if missing."""
    row = conn.execute(
        """
        SELECT objective_id, title, description, created_at
        FROM objectives
        WHERE objective_id = ?
        """,
        (objective_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "objective_id": str(row[0]),
        "title": str(row[1]),
        "description": str(row[2]),
        "created_at": str(row[3]),
    }


def insert_competency(
    conn: sqlite3.Connection,
    *,
    competency_id: str,
    title: str,
    description: str,
    created_at: str,
) -> None:
    """Insert a new competency row."""
    conn.execute(
        """
        INSERT INTO competencies (competency_id, title, description, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (competency_id, title, description, created_at),
    )


def insert_objective(
    conn: sqlite3.Connection,
    *,
    objective_id: str,
    title: str,
    description: str,
    created_at: str,
) -> None:
    """Insert a new objective row."""
    conn.execute(
        """
        INSERT INTO objectives (objective_id, title, description, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (objective_id, title, description, created_at),
    )


def insert_competency_objective(
    conn: sqlite3.Connection,
    *,
    competency_id: str,
    objective_id: str,
    created_at: str,
) -> None:
    """Link an objective to a competency."""
    conn.execute(
        """
        INSERT INTO competency_objectives (competency_id, objective_id, created_at)
        VALUES (?, ?, ?)
        """,
        (competency_id, objective_id, created_at),
    )


def list_objective_competency_ids(conn: sqlite3.Connection, objective_id: str) -> list[str]:
    """Return all competency IDs linked to the given objective, ordered deterministically."""
    rows = conn.execute(
        """
        SELECT competency_id
        FROM competency_objectives
        WHERE objective_id = ?
        ORDER BY competency_id
        """,
        (objective_id,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def search_competencies(conn: sqlite3.Connection, query: str) -> list[dict[str, Any]]:
    """Search competencies case-insensitively across title and description."""
    pattern = f"%{_escape_like(query.lower())}%"
    rows = conn.execute(
        """
        SELECT competency_id, title, description, created_at
        FROM competencies
        WHERE LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(description) LIKE ? ESCAPE '\\'
        ORDER BY created_at, competency_id
        """,
        (pattern, pattern),
    ).fetchall()
    return [
        {
            "competency_id": str(row[0]),
            "title": str(row[1]),
            "description": str(row[2]),
            "created_at": str(row[3]),
        }
        for row in rows
    ]


def search_objectives(conn: sqlite3.Connection, query: str) -> list[dict[str, Any]]:
    """Search objectives case-insensitively across title and description."""
    pattern = f"%{_escape_like(query.lower())}%"
    rows = conn.execute(
        """
        SELECT objective_id, title, description, created_at
        FROM objectives
        WHERE LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(description) LIKE ? ESCAPE '\\'
        ORDER BY created_at, objective_id
        """,
        (pattern, pattern),
    ).fetchall()
    return [
        {
            "objective_id": str(row[0]),
            "title": str(row[1]),
            "description": str(row[2]),
            "created_at": str(row[3]),
        }
        for row in rows
    ]


# --- Observations ---


def insert_observation(
    conn: sqlite3.Connection,
    *,
    observation_id: str,
    workspace_id: str,
    objective_id: str,
    kind: str,
    note: str | None,
    created_at: str,
) -> None:
    """Insert a contextual learning observation row."""
    conn.execute(
        """
        INSERT INTO observations (
            observation_id, workspace_id, objective_id, kind, note, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (observation_id, workspace_id, objective_id, kind, note, created_at),
    )


# --- Assessments ---


def insert_assessment(
    conn: sqlite3.Connection,
    *,
    assessment_id: str,
    workspace_id: str,
    schema_version: int,
    questionnaire_json: str,
    rubric_json: str,
    questionnaire_sha256: str,
    created_at: str,
) -> None:
    """Insert a registered assessment row."""
    conn.execute(
        """
        INSERT INTO assessments (
            assessment_id, workspace_id, schema_version,
            questionnaire_json, rubric_json, questionnaire_sha256, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            assessment_id,
            workspace_id,
            schema_version,
            questionnaire_json,
            rubric_json,
            questionnaire_sha256,
            created_at,
        ),
    )


def insert_assessment_objective(
    conn: sqlite3.Connection,
    *,
    assessment_id: str,
    objective_id: str,
) -> None:
    """Link an assessment to a declared objective."""
    conn.execute(
        """
        INSERT INTO assessment_objectives (assessment_id, objective_id)
        VALUES (?, ?)
        """,
        (assessment_id, objective_id),
    )


def list_assessment_objective_ids(conn: sqlite3.Connection, assessment_id: str) -> list[str]:
    """Return all objective IDs linked to an assessment, ordered deterministically."""
    rows = conn.execute(
        """
        SELECT objective_id
        FROM assessment_objectives
        WHERE assessment_id = ?
        ORDER BY objective_id
        """,
        (assessment_id,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def get_assessment_by_id(conn: sqlite3.Connection, assessment_id: str) -> dict[str, Any] | None:
    """Fetch an assessment row by its primary key, or None if missing."""
    row = conn.execute(
        """
        SELECT
            assessment_id,
            workspace_id,
            schema_version,
            questionnaire_json,
            rubric_json,
            questionnaire_sha256,
            created_at
        FROM assessments
        WHERE assessment_id = ?
        """,
        (assessment_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "assessment_id": str(row[0]),
        "workspace_id": str(row[1]),
        "schema_version": int(row[2]),
        "questionnaire_json": str(row[3]),
        "rubric_json": str(row[4]),
        "questionnaire_sha256": str(row[5]) if row[5] is not None else None,
        "created_at": str(row[6]),
    }


def list_assessments(
    conn: sqlite3.Connection,
    *,
    workspace_id: str | None,
) -> list[dict[str, Any]]:
    """List assessments, optionally filtered to a single workspace."""
    if workspace_id is None:
        rows = conn.execute(
            """
            SELECT assessment_id, workspace_id, schema_version, questionnaire_sha256, created_at
            FROM assessments
            ORDER BY created_at, assessment_id
            """
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT assessment_id, workspace_id, schema_version, questionnaire_sha256, created_at
            FROM assessments
            WHERE workspace_id = ?
            ORDER BY created_at, assessment_id
            """,
            (workspace_id,),
        ).fetchall()
    return [
        {
            "assessment_id": str(row[0]),
            "workspace_id": str(row[1]),
            "schema_version": int(row[2]),
            "questionnaire_sha256": str(row[3]) if row[3] is not None else None,
            "created_at": str(row[4]),
        }
        for row in rows
    ]


# --- Attempts & Responses ---


def get_attempt_by_id(conn: sqlite3.Connection, attempt_id: str) -> dict[str, Any] | None:
    """Fetch an attempt row by its primary key, or None if missing."""
    row = conn.execute(
        """
        SELECT
            attempt_id,
            assessment_id,
            workspace_id,
            schema_version,
            status,
            accumulated_active_ns,
            time_limit_ns,
            wall_clock_duration_ns,
            created_at,
            updated_at,
            terminated_at
        FROM attempts
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "attempt_id": str(row[0]),
        "assessment_id": str(row[1]),
        "workspace_id": str(row[2]),
        "schema_version": int(row[3]),
        "status": str(row[4]),
        "accumulated_active_ns": int(row[5]),
        "time_limit_ns": int(row[6]) if row[6] is not None else None,
        "wall_clock_duration_ns": int(row[7]),
        "created_at": str(row[8]),
        "updated_at": str(row[9]),
        "terminated_at": str(row[10]) if row[10] is not None else None,
    }


def has_non_terminal_attempt_for_assessment(
    conn: sqlite3.Connection,
    assessment_id: str,
) -> bool:
    """Return True if any ACTIVE or PAUSED attempt exists for the given assessment."""
    row = conn.execute(
        """
        SELECT 1
        FROM attempts
        WHERE assessment_id = ? AND status IN ('ACTIVE', 'PAUSED')
        LIMIT 1
        """,
        (assessment_id,),
    ).fetchone()
    return row is not None


def insert_attempt(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    assessment_id: str,
    workspace_id: str,
    schema_version: int,
    status: str,
    accumulated_active_ns: int,
    time_limit_ns: int | None,
    wall_clock_duration_ns: int,
    created_at: str,
    updated_at: str,
) -> None:
    """Insert a new attempt row."""
    conn.execute(
        """
        INSERT INTO attempts (
            attempt_id,
            assessment_id,
            workspace_id,
            schema_version,
            status,
            accumulated_active_ns,
            time_limit_ns,
            wall_clock_duration_ns,
            created_at,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            attempt_id,
            assessment_id,
            workspace_id,
            schema_version,
            status,
            accumulated_active_ns,
            time_limit_ns,
            wall_clock_duration_ns,
            created_at,
            updated_at,
        ),
    )


def update_attempt_state(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    status: str,
    accumulated_active_ns: int,
    wall_clock_duration_ns: int,
    updated_at: str,
    terminated_at: str | None = None,
) -> None:
    """Update an attempt's lifecycle status, timing totals, and optional terminated_at."""
    conn.execute(
        """
        UPDATE attempts
        SET
            status = ?,
            accumulated_active_ns = ?,
            wall_clock_duration_ns = ?,
            updated_at = ?,
            terminated_at = ?
        WHERE attempt_id = ?
        """,
        (
            status,
            accumulated_active_ns,
            wall_clock_duration_ns,
            updated_at,
            terminated_at,
            attempt_id,
        ),
    )


def update_attempt_timing(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    accumulated_active_ns: int,
    wall_clock_duration_ns: int,
    updated_at: str,
) -> None:
    """Persist updated monotonic active time and wall-clock duration for an attempt."""
    conn.execute(
        """
        UPDATE attempts
        SET
            accumulated_active_ns = ?,
            wall_clock_duration_ns = ?,
            updated_at = ?
        WHERE attempt_id = ?
        """,
        (accumulated_active_ns, wall_clock_duration_ns, updated_at, attempt_id),
    )


def upsert_attempt_response(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    question_id: str,
    response_status: str,
    payload_json: str | None,
    updated_at: str,
) -> None:
    """Insert or update a question response row preserving the Response State Triad."""
    conn.execute(
        """
        INSERT INTO attempt_responses (
            attempt_id, question_id, response_status, payload_json, updated_at
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(attempt_id, question_id) DO UPDATE SET
            response_status = excluded.response_status,
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        """,
        (attempt_id, question_id, response_status, payload_json, updated_at),
    )


def list_attempt_responses(conn: sqlite3.Connection, attempt_id: str) -> list[dict[str, Any]]:
    """List all response rows for an attempt ordered deterministically by question_id."""
    rows = conn.execute(
        """
        SELECT attempt_id, question_id, response_status, payload_json, updated_at
        FROM attempt_responses
        WHERE attempt_id = ?
        ORDER BY question_id
        """,
        (attempt_id,),
    ).fetchall()
    return [
        {
            "attempt_id": str(row[0]),
            "question_id": str(row[1]),
            "response_status": str(row[2]),
            "payload_json": str(row[3]) if row[3] is not None else None,
            "updated_at": str(row[4]),
        }
        for row in rows
    ]


def insert_interaction(
    conn: sqlite3.Connection,
    *,
    interaction_id: str,
    attempt_id: str,
    disposition: str,
    created_at: str,
    updated_at: str,
) -> None:
    """Insert a 1:1 post-attempt interaction row."""
    conn.execute(
        """
        INSERT INTO interactions (
            interaction_id, attempt_id, disposition, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (interaction_id, attempt_id, disposition, created_at, updated_at),
    )


def get_interaction_by_attempt_id(
    conn: sqlite3.Connection,
    attempt_id: str,
) -> dict[str, Any] | None:
    """Fetch a post-attempt interaction row by its unique attempt_id, or None if missing."""
    row = conn.execute(
        """
        SELECT interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
        FROM interactions
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "interaction_id": str(row[0]),
        "attempt_id": str(row[1]),
        "disposition": str(row[2]),
        "deferred_at": str(row[3]) if row[3] is not None else None,
        "created_at": str(row[4]),
        "updated_at": str(row[5]),
    }


def update_interaction_deferred_at(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    deferred_at: str | None,
    updated_at: str,
) -> None:
    """Update an interaction's deferred_at marker and updated_at timestamp."""
    conn.execute(
        """
        UPDATE interactions
        SET deferred_at = ?, updated_at = ?
        WHERE attempt_id = ?
        """,
        (deferred_at, updated_at, attempt_id),
    )


def update_interaction_disposition(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    disposition: str,
    deferred_at: str | None,
    updated_at: str,
) -> None:
    """Update an interaction's disposition, deferred_at marker, and updated_at timestamp."""
    conn.execute(
        """
        UPDATE interactions
        SET disposition = ?, deferred_at = ?, updated_at = ?
        WHERE attempt_id = ?
        """,
        (disposition, deferred_at, updated_at, attempt_id),
    )


# --- Debrief Checkpoints ---


def get_debrief_checkpoint_by_attempt_id(
    conn: sqlite3.Connection,
    attempt_id: str,
) -> dict[str, Any] | None:
    """Fetch a debrief checkpoint row by attempt_id, or None if missing."""
    row = conn.execute(
        """
        SELECT attempt_id, stage, summary, open_probes_json, updated_at
        FROM debrief_checkpoints
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "attempt_id": str(row[0]),
        "stage": str(row[1]),
        "summary": str(row[2]),
        "open_probes_json": str(row[3]),
        "updated_at": str(row[4]),
    }


def upsert_debrief_checkpoint(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    stage: str,
    summary: str,
    open_probes_json: str,
    updated_at: str,
) -> None:
    """Insert or overwrite the single lightweight debrief checkpoint for an attempt."""
    conn.execute(
        """
        INSERT INTO debrief_checkpoints (attempt_id, stage, summary, open_probes_json, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(attempt_id) DO UPDATE SET
            stage = excluded.stage,
            summary = excluded.summary,
            open_probes_json = excluded.open_probes_json,
            updated_at = excluded.updated_at
        """,
        (attempt_id, stage, summary, open_probes_json, updated_at),
    )


# --- Consolidations & Mastery Evidence ---


def get_consolidated_interaction_by_attempt_id(
    conn: sqlite3.Connection,
    attempt_id: str,
) -> dict[str, Any] | None:
    """Fetch a consolidated interaction row by its unique attempt_id, or None if missing."""
    row = conn.execute(
        """
        SELECT
            consolidation_id,
            interaction_id,
            attempt_id,
            assessment_id,
            workspace_id,
            evaluation_id,
            consolidated_at
        FROM consolidated_interactions
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "consolidation_id": str(row[0]),
        "interaction_id": str(row[1]),
        "attempt_id": str(row[2]),
        "assessment_id": str(row[3]),
        "workspace_id": str(row[4]),
        "evaluation_id": str(row[5]),
        "consolidated_at": str(row[6]),
    }


def insert_consolidated_interaction(
    conn: sqlite3.Connection,
    *,
    consolidation_id: str,
    interaction_id: str,
    attempt_id: str,
    assessment_id: str,
    workspace_id: str,
    evaluation_id: str,
    consolidated_at: str,
) -> None:
    """Insert a consolidated interaction row enforcing 4-way relational integrity."""
    conn.execute(
        """
        INSERT INTO consolidated_interactions (
            consolidation_id,
            interaction_id,
            attempt_id,
            assessment_id,
            workspace_id,
            evaluation_id,
            consolidated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            consolidation_id,
            interaction_id,
            attempt_id,
            assessment_id,
            workspace_id,
            evaluation_id,
            consolidated_at,
        ),
    )


def insert_consolidated_objective_evidence(
    conn: sqlite3.Connection,
    *,
    evidence_id: str,
    consolidation_id: str,
    objective_id: str,
    attainment: str,
    rationale: str,
    created_at: str,
) -> None:
    """Insert a rolled-up objective evidence row for a consolidated interaction."""
    conn.execute(
        """
        INSERT INTO consolidated_objective_evidence (
            evidence_id,
            consolidation_id,
            objective_id,
            attainment,
            rationale,
            created_at
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (evidence_id, consolidation_id, objective_id, attainment, rationale, created_at),
    )


def list_consolidated_evidence_for_mastery(
    conn: sqlite3.Connection,
    *,
    workspace_id: str | None,
    objective_id: str | None = None,
) -> list[dict[str, Any]]:
    """List consolidated objective evidence joined solely against objectives for mastery views.

    Excludes unconsolidated interactions, observations, and raw evaluations by construction.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if workspace_id is not None:
        clauses.append("ci.workspace_id = ?")
        params.append(workspace_id)
    if objective_id is not None:
        clauses.append("coe.objective_id = ?")
        params.append(objective_id)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT
            ci.consolidation_id,
            ci.attempt_id,
            ci.assessment_id,
            ci.workspace_id,
            ci.evaluation_id,
            ci.consolidated_at,
            coe.objective_id,
            o.title,
            coe.attainment,
            coe.rationale
        FROM consolidated_interactions ci
        JOIN consolidated_objective_evidence coe ON coe.consolidation_id = ci.consolidation_id
        JOIN objectives o ON o.objective_id = coe.objective_id
        {where_sql}
        ORDER BY ci.consolidated_at ASC, ci.consolidation_id ASC, coe.objective_id ASC
        """,
        tuple(params),
    ).fetchall()
    return [
        {
            "consolidation_id": str(row[0]),
            "attempt_id": str(row[1]),
            "assessment_id": str(row[2]),
            "workspace_id": str(row[3]),
            "evaluation_id": str(row[4]),
            "consolidated_at": str(row[5]),
            "objective_id": str(row[6]),
            "objective_title": str(row[7]),
            "attainment": str(row[8]),
            "rationale": str(row[9]),
        }
        for row in rows
    ]


# --- Evaluations ---


def get_evaluation_by_attempt_id(
    conn: sqlite3.Connection,
    attempt_id: str,
) -> dict[str, Any] | None:
    """Fetch an evaluation row by its unique attempt_id, or None if missing."""
    row = conn.execute(
        """
        SELECT evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
        FROM evaluations
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "evaluation_id": str(row[0]),
        "attempt_id": str(row[1]),
        "assessment_id": str(row[2]),
        "evaluation_json": str(row[3]),
        "created_at": str(row[4]),
    }


def insert_evaluation(
    conn: sqlite3.Connection,
    *,
    evaluation_id: str,
    attempt_id: str,
    assessment_id: str,
    evaluation_json: str,
    created_at: str,
) -> None:
    """Insert a new evaluation row bound 1:1 to an attempt."""
    conn.execute(
        """
        INSERT INTO evaluations (
            evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (evaluation_id, attempt_id, assessment_id, evaluation_json, created_at),
    )


# --- Status Queries ---


def get_active_attempt(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Return the single daemon-wide ACTIVE attempt summary row, or None."""
    row = conn.execute(
        """
        SELECT attempt_id, assessment_id, workspace_id, accumulated_active_ns, time_limit_ns
        FROM attempts
        WHERE status = 'ACTIVE'
        LIMIT 1
        """
    ).fetchone()
    if row is None:
        return None
    return {
        "attempt_id": str(row[0]),
        "assessment_id": str(row[1]),
        "workspace_id": str(row[2]),
        "accumulated_active_ns": int(row[3]),
        "time_limit_ns": int(row[4]) if row[4] is not None else None,
    }


def list_paused_attempts(
    conn: sqlite3.Connection,
    *,
    workspace_id: str | None,
) -> list[dict[str, Any]]:
    """List PAUSED attempts, optionally filtered to a single workspace."""
    if workspace_id is None:
        rows = conn.execute(
            """
            SELECT attempt_id, assessment_id, workspace_id, accumulated_active_ns, time_limit_ns
            FROM attempts
            WHERE status = 'PAUSED'
            ORDER BY updated_at, attempt_id
            """
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT attempt_id, assessment_id, workspace_id, accumulated_active_ns, time_limit_ns
            FROM attempts
            WHERE status = 'PAUSED' AND workspace_id = ?
            ORDER BY updated_at, attempt_id
            """,
            (workspace_id,),
        ).fetchall()
    return [
        {
            "attempt_id": str(row[0]),
            "assessment_id": str(row[1]),
            "workspace_id": str(row[2]),
            "accumulated_active_ns": int(row[3]),
            "time_limit_ns": int(row[4]) if row[4] is not None else None,
        }
        for row in rows
    ]


def list_interactions_for_status(
    conn: sqlite3.Connection,
    *,
    workspace_id: str | None,
    include_abandoned: bool,
) -> list[dict[str, Any]]:
    """List interaction rows joined with attempts and evaluation presence for status snapshots."""
    clauses: list[str] = []
    params: list[Any] = []
    if workspace_id is not None:
        clauses.append("a.workspace_id = ?")
        params.append(workspace_id)
    if not include_abandoned:
        clauses.append("i.disposition != 'ABANDONED'")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT
            i.attempt_id,
            a.assessment_id,
            a.workspace_id,
            i.disposition,
            i.deferred_at,
            i.updated_at,
            CASE WHEN e.evaluation_id IS NOT NULL THEN 1 ELSE 0 END AS has_evaluation
        FROM interactions i
        JOIN attempts a ON a.attempt_id = i.attempt_id
        LEFT JOIN evaluations e ON e.attempt_id = i.attempt_id
        {where_sql}
        ORDER BY i.created_at, i.attempt_id
        """,
        tuple(params),
    ).fetchall()
    return [
        {
            "attempt_id": str(row[0]),
            "assessment_id": str(row[1]),
            "workspace_id": str(row[2]),
            "disposition": str(row[3]),
            "deferred_at": str(row[4]) if row[4] is not None else None,
            "updated_at": str(row[5]),
            "has_evaluation": bool(row[6]),
        }
        for row in rows
    ]

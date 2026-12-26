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
